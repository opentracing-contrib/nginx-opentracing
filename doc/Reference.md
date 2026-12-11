# Reference

## Directives

### `opentracing`

- **syntax** `opentracing on|off`
- **default**: `off`
- **context**: `http`, `server`, `location`

Enables or disables OpenTracing for NGINX requests.

### `opentracing_load_tracer`

- **syntax** `opentracing_load_tracer <tracer_library> <tracer_config_file>`
- **context**: `http`, `server`

Dynamically loads in a tracer implementing the OpenTracing dynamic loading interface.
`tracer_library` provides the path to the tracer's OpenTracing plugin, and `tracer_config_file`
provides a path to a JSON configuration for the tracer. See the vendor's documentation for
details on the format of the JSON configuration.

### `opentracing_propagate_context`

- **syntax** `opentracing_propagate_context`
- **context**: `http`, `server`, `location`

Propagates the active span context for upstream requests. (See
[inject-extract](https://opentracing.io/docs/overview/inject-extract))

### `opentracing_fastcgi_propagate_context`

- **syntax** `opentracing_fastcgi_propagate_context`
- **context**: `http`, `server`, `location`

Propagates the active span context for FastCGI requests. (See
[inject-extract](https://opentracing.io/docs/overview/inject-extract))

### `opentracing_grpc_propagate_context`

- **syntax** `opentracing_grpc_propagate_context`
- **context**: `http`, `server`, `location`

Propagates the active span context for gRPC requests. (See
[inject-extract](https://opentracing.io/docs/overview/inject-extract))

### `opentracing_trace_locations`

- **syntax** `opentracing_trace_locations on|off`
- **default**: `on`
- **context**: `http`, `server`, `location`

Enables the creation of OpenTracing spans for location blocks within a request.

### `opentracing_operation_name`

- **syntax** `opentracing_operation_name <operation_name>`
- **default**: The name of the first location block entered.
- **context**: `http`, `server`, `location`

Sets the [operation name](https://github.com/opentracing/specification/blob/master/specification.md#start-a-new-span)
of the span for an NGINX request.

### `opentracing_location_operation_name`

- **syntax** `opentracing_location_operation_name <operation_name>`
- **default**: The name of the location block.
- **context**: `http`, `server`, `location`

Sets the [operation name](https://github.com/opentracing/specification/blob/master/specification.md#start-a-new-span)
of the span for an NGINX location block.

### `opentracing_trust_incoming_span`

- **syntax** `opentracing_trust_incoming_span on|off`
- **default**: `off`
- **context**: `http`, `server`, `location`

Enables or disables using OpenTracing spans from incoming requests as parent for created ones.
Enable only when the caller is trusted (for example a traced service in front of NGINX);
at the edge, incoming trace headers are client-controlled.

### `opentracing_tag`

- **syntax** `opentracing_tag <key> <value>`
- **context**: `http`, `server`, `location`

Sets a [tag](https://github.com/opentracing/specification/blob/master/specification.md#set-a-span-tag)
with the given `key` and `value` for an NGINX span.

Spans also carry default tags, including `http.url`. Its value uses the
normalized current URI (`$uri`): percent-decoded, `.`/`..` resolved, and
reflecting rewrites and internal redirects — not the original request URI.
The query string is excluded, so secrets in query parameters are not stored
in traces.

`opentracing_tag http.url ...` overrides the default only on location
spans (with `opentracing_trace_locations on`, the default): the request
span always carries the default `http.url`, so the two spans can differ.
Note that `$request_uri` includes the query string.

## Variables

### `opentracing_context_`_name_

Expands to the a value of the active span context; the last part of the variable
name is the span context's header converted to lower case with dashes replaced by
underscores.

### `opentracing_binary_context`

Expands to a binary string representation of the active span.
