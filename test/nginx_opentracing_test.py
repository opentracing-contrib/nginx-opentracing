import base64
import http.client
import json
import os
import shutil
import stat
import struct
import subprocess
import tempfile
import time
import unittest
import uuid
import warnings

import app_pb2 as app_messages
import app_pb2_grpc as app_service
import docker
import grpc

# Mock tracer wire format for the x-ot-span-context header: base64 of
# little-endian uint64 trace_id, uint64 span_id, uint32 baggage count.
INCOMING_TRACE_ID = 0x1111222233334444
INCOMING_SPAN_ID = 0x5555666677778888


def incoming_span_context_header():
    blob = struct.pack("<QQI", INCOMING_TRACE_ID, INCOMING_SPAN_ID, 0)
    return {"x-ot-span-context": base64.b64encode(blob).decode()}


def has_incoming_reference(span):
    return any(
        ref["trace_id"] == f"{INCOMING_TRACE_ID:016x}"
        and ref["span_id"] == f"{INCOMING_SPAN_ID:016x}"
        for ref in span["references"]
    )


def get_docker_client():
    with warnings.catch_warnings():
        # Silence warnings due to use of deprecated methods within dockerpy
        # See https://github.com/docker/docker-py/pull/2931
        warnings.filterwarnings(
            "ignore",
            message="distutils Version classes are deprecated.*",
            category=DeprecationWarning,
        )

        return docker.from_env()


def mock_span_context_header(trace_id, span_id):
    # MockTracer text-map format: base64 of (trace_id, span_id, baggage
    # count) as little-endian integers, per opentracing-cpp propagation.cpp.
    raw = struct.pack("<QQI", trace_id, span_id, 0)
    return base64.b64encode(raw).decode()


class NginxOpenTracingTest(unittest.TestCase):
    def setUp(self):
        # Anchor to this file's directory, not cwd: a failed tearDown in an
        # earlier test must not cascade into every later setUp.
        self.testdir = os.path.dirname(os.path.abspath(__file__))
        self.workdir = os.path.join(tempfile.mkdtemp(), "environment")
        # Register cleanup before anything that can fail: unittest skips
        # tearDown when setUp raises, but addCleanup callbacks still run.
        # _cleanup is safe for a partially completed setUp and idempotent
        # (tearDown calls it again on the success path).
        self._cleaned = False
        self.grpcConn = None
        self.running = False
        self.addCleanup(self._cleanup)
        shutil.copytree(os.path.join(self.testdir, "environment"), self.workdir)
        os.chdir(self.workdir)

        # Make sure trace output is writable
        os.chmod(
            os.path.join(self.workdir, "traces", "nginx.json"),
            stat.S_IRWXU | stat.S_IRWXG | stat.S_IRWXO,
        )

        # Unique compose project per run, so suites in parallel
        # worktrees/sessions don't collide on container names or the
        # default project name. Host ports are assigned by Docker
        # (ephemeral) and read back after startup; picking a free port
        # ourselves would race other processes for it.
        self.project = f"environment-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.environment_handle = subprocess.Popen(
            [
                "docker",
                "compose",
                "-p",
                self.project,
                "up",
                "--wait",
                "--wait-timeout",
                "60",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.running = True
        self.client = get_docker_client()
        self.wait_for_containers()
        self.http_port = self._mapped_port(8080)
        self.grpc_port = self._mapped_port(8081)

        # Wait so that backend can come up.
        # TODO: replace with something better
        time.sleep(5)

        self.conn = http.client.HTTPConnection("localhost", self.http_port, timeout=5)

        # The gRPC connection is created lazily by _setup_grpc.

    def _mapped_port(self, container_port):
        """Host port Docker assigned to a published container port."""
        for container in self.client.containers.list(
            filters={"label": f"com.docker.compose.project={self.project}"}
        ):
            if container.labels.get("com.docker.compose.service") != "nginx":
                continue
            bindings = container.attrs["NetworkSettings"]["Ports"][
                f"{container_port}/tcp"
            ]
            return int(bindings[0]["HostPort"])
        raise RuntimeError(f"nginx container not found for project {self.project}")

    def wait_for_containers(self, expected_containers=None):
        if expected_containers is None:
            expected_containers = ["nginx", "backend", "php_fpm", "grpc_backend"]

        timeout = time.time() + 120
        while True:
            try:
                # Match only this run's containers (by compose project
                # label), not names other parallel runs may also use.
                containers = {
                    c.labels.get("com.docker.compose.service"): c.status
                    for c in self.client.containers.list(
                        all=True,
                        filters={"label": f"com.docker.compose.project={self.project}"},
                    )
                }

                ready = all(
                    containers.get(expected) == "running"
                    for expected in expected_containers
                )

                if ready:
                    break

                if time.time() > timeout:
                    raise TimeoutError(
                        f"Containers not ready in time. Current containers: {containers}"
                    )
                time.sleep(0.5)
            except docker.errors.APIError as e:
                if time.time() > timeout:
                    raise TimeoutError(f"Docker API error: {e!s}") from e
                time.sleep(0.5)

    def _logEnvironment(self):
        logdir = os.environ["LOG_DIR"]
        test_log = os.path.join(logdir, self._testMethodName)
        if os.path.exists(test_log):
            shutil.rmtree(test_log)
        os.makedirs(test_log)

        with open(os.path.join(test_log, "docker_compose_stdout"), "w") as out:
            out.write(str(getattr(self, "environment_stdout", "")))
        with open(os.path.join(test_log, "docker_compose_stderr"), "w") as out:
            out.write(str(getattr(self, "environment_stderr", "")))

        # Logs are diagnostics: a missing file (e.g. nginx never started)
        # must not mask the real test failure.
        for src_name, dst_name in (
            ("traces/nginx.json", "nginx-trace.json"),
            ("logs/debug.log", "nginx-debug.log"),
            ("logs/error.log", "nginx-error.log"),
        ):
            src = os.path.join(self.workdir, src_name)
            if os.path.exists(src):
                shutil.copyfile(src, os.path.join(test_log, dst_name))

    def _setup_grpc(self):
        """Set up gRPC connection only when needed"""
        if self.grpcConn is None:
            self.grpcConn = grpc.insecure_channel(f"localhost:{self.grpc_port}")
            try:
                grpc.channel_ready_future(self.grpcConn).result(timeout=10)
            except grpc.FutureTimeoutError as err:
                raise RuntimeError("Error connecting to gRPC server") from err
        return self.grpcConn

    def _cleanup(self):
        if getattr(self, "_cleaned", False):
            return
        self._cleaned = True
        try:
            self._stopDocker()

            if "LOG_DIR" in os.environ and hasattr(self, "workdir"):
                self._logEnvironment()
        finally:
            # Always restore cwd and close handles, even when logging or
            # stopping Docker failed above.
            os.chdir(
                getattr(
                    self,
                    "testdir",
                    os.path.dirname(os.path.abspath(__file__)),
                )
            )
            if getattr(self, "client", None) is not None:
                self.client.close()
            if getattr(self, "conn", None) is not None:
                self.conn.close()

    def tearDown(self):
        self._cleanup()

    def _stopDocker(self):
        # Close any active gRPC connection before Docker operations that might fork
        if getattr(self, "grpcConn", None) is not None:
            self.grpcConn.close()
            self.grpcConn = None

        if not getattr(self, "running", False):
            return
        self.running = False
        subprocess.check_call(
            [
                "docker",
                "compose",
                "-p",
                getattr(self, "project", "environment"),
                "down",
            ]
        )
        stdout, stderr = self.environment_handle.communicate()
        self.environment_stdout = stdout
        self.environment_stderr = stderr
        self.environment_returncode = self.environment_handle.returncode

    def _stopEnvironment(self):
        if not self.running:
            return
        self._stopDocker()
        self.assertEqual(self.environment_returncode, 0)
        with open(os.path.join(self.workdir, "traces", "nginx.json")) as f:
            self.nginx_traces = json.load(f)

    def testTrivialRequest(self):
        self.conn.request("GET", "/")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)

    def testManualPropagation(self):
        self.conn.request("GET", "/manual-propagation")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)

    def testNoTraceLocations(self):
        self.conn.request("GET", "/no-trace-locations")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 1)

    def testSubrequestTracing(self):
        self.conn.request("GET", "/subrequest")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 4)
        subrequest_span = self.nginx_traces[1]
        request_span = self.nginx_traces[3]
        self.assertEqual(subrequest_span["operation_name"], "/auth")
        self.assertEqual(subrequest_span["tags"]["http.status_code"], 200)
        self.assertEqual(request_span["operation_name"], "/subrequest")
        self.assertEqual(request_span["tags"]["http.status_code"], 200)

    def testInternalRedirect(self):
        self.conn.request("GET", "/internal-redirect")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 3)

    def testCustomTag(self):
        self.conn.request("GET", "/custom-tag")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)

        location_span = self.nginx_traces[0]
        self.assertEqual(location_span["tags"]["custom_tag_1"], "123")

    def testMultipleTags(self):
        self.conn.request("GET", "/test-multiple-custom-tags")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)

        location_span = self.nginx_traces[0]
        # assert tags that should NOT be in this trace
        self.assertNotIn("custom_tag_1", location_span["tags"])
        self.assertNotIn("second_server_tag", location_span["tags"])
        self.assertNotIn("second_server_location_tag", location_span["tags"])
        # assert tags that should be in this trace
        self.assertEqual(location_span["tags"]["first_server_tag"], "dummy1")
        self.assertEqual(location_span["tags"]["custom_tag_2"], "quoted_string")
        self.assertEqual(location_span["tags"]["custom_tag_3"], "another_quoted_string")
        self.assertEqual(location_span["tags"]["custom_tag_4"], "number_123")

    def testFastcgiPropagation(self):
        self.conn.request("GET", "/php-fpm")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)

    def testCustomOperationName(self):
        self.conn.request("GET", "/custom-operation-name")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)
        location_span = self.nginx_traces[0]
        request_span = self.nginx_traces[1]
        self.assertEqual(location_span["operation_name"], "custom_location_op")
        self.assertEqual(request_span["operation_name"], "custom_request_op")

    def testBinaryContext(self):
        self.conn.request("GET", "/binary-context")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)

    def testUntracedSubrequestParentContext(self):
        # The auth subrequest has log_subrequest off, so it has no trace of
        # its own. Both trace variable forms expanded in it must fall back
        # to the parent request's context: the backend asserts both the
        # propagated header and the binary header are present and
        # non-empty, and only the main request's two spans are recorded.
        self.conn.request("GET", "/subrequest-no-trace")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)

    def testNoTracingLocation(self):
        # Tracing off: both trace variable forms must expand to empty, not
        # fail the request, and no spans are created. Status alone does
        # not catch a regression (proxy tolerates the variable error), so
        # also assert the old error-level expansion failure is absent from
        # the NGINX log.
        self.conn.request("GET", "/no-tracing")
        response = self.conn.getresponse()
        # 200 here also proves both variables expanded empty: the backend
        # asserts both forwarded headers are absent (NGINX omits headers
        # whose configured value is empty).
        self.assertEqual(response.status, 200)
        with open(os.path.join(self.workdir, "logs", "debug.log")) as f:
            log = f.read()
        # Neither variable form may log its error-level expansion failure.
        # The third pattern is the pre-fix binary handler's message, which
        # used the wrong (context) variable name.
        for message in (
            "failed to expand opentracing_context_x_ot_span_context for request",
            "failed to expand opentracing_binary_context for request",
            "failed to expand opentracing_context_ for request",
        ):
            self.assertNotIn(message, log)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 0)

    def testTrustIncomingSpanOn(self):
        headers = {
            "x-ot-span-context": mock_span_context_header(0x1234ABCD, 0x5678EF90)
        }
        self.conn.request("GET", "/trust-incoming", headers=headers)
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)
        request_span = self.nginx_traces[1]
        self.assertEqual(
            request_span["references"],
            [
                {
                    "reference_type": "CHILD_OF",
                    "trace_id": "000000001234abcd",
                    "span_id": "000000005678ef90",
                }
            ],
        )

    def testTrustIncomingSpanOff(self):
        headers = {
            "x-ot-span-context": mock_span_context_header(0x1234ABCD, 0x5678EF90)
        }
        self.conn.request("GET", "/no-trust-incoming", headers=headers)
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)
        request_span = self.nginx_traces[1]
        self.assertEqual(request_span["references"], [])

    def testInternalRedirectToTracingOff(self):
        # Internal redirect lands in an opentracing-off location: variable
        # expansion there must still see the request's existing trace, so
        # the propagated header reaches the backend (asserted there).
        self.conn.request("GET", "/redirect-to-off")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)

    def testHttpUrlTagExcludesQueryString(self):
        self.conn.request("GET", "/?token=supersecret")
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)
        for span in self.nginx_traces:
            http_url = span["tags"]["http.url"]
            self.assertNotIn("?", http_url)
            self.assertNotIn("token", http_url)
            self.assertNotIn("supersecret", http_url)
            self.assertTrue(http_url.endswith("/"))

    def testUntrustedIncomingSpanIgnoredByDefault(self):
        self.conn.request("GET", "/", headers=incoming_span_context_header())
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)
        for span in self.nginx_traces:
            self.assertFalse(has_incoming_reference(span))
            self.assertNotEqual(
                span["span_context"]["trace_id"], f"{INCOMING_TRACE_ID:016x}"
            )

    def testTrustedIncomingSpanUsedWhenEnabled(self):
        self.conn.request("GET", "/trusted", headers=incoming_span_context_header())
        response = self.conn.getresponse()
        self.assertEqual(response.status, 200)
        self._stopEnvironment()

        self.assertEqual(len(self.nginx_traces), 2)
        self.assertTrue(any(has_incoming_reference(span) for span in self.nginx_traces))

    def testGrpcPropagation(self):
        # Set up gRPC just for this test
        grpc_conn = self._setup_grpc()
        app = app_service.AppStub(grpc_conn)
        try:
            app.CheckTraceHeader(app_messages.Empty())
        finally:
            if self.grpcConn is not None:
                self.grpcConn.close()
                self.grpcConn = None
        self._stopEnvironment()
        self.assertEqual(len(self.nginx_traces), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
