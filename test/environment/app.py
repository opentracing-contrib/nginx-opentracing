from flask import Flask, request

app = Flask(__name__)


@app.route("/has-span-context")
def has_span_context():
    assert "x-ot-span-context" in request.headers
    return "Flask Dockerized"


@app.route("/has-binary-context")
def has_binary_context():
    assert request.headers.get("x-ot-span-context-bin")
    return "Flask Dockerized"


@app.route("/has-span-and-binary-context")
def has_span_and_binary_context():
    assert "x-ot-span-context" in request.headers
    assert request.headers.get("x-ot-span-context-bin")
    return "Flask Dockerized"


@app.route("/always-ok")
def always_ok():
    return "Flask Dockerized"


@app.route("/no-span-context")
def no_span_context():
    assert "x-ot-span-context" not in request.headers
    assert "x-ot-span-context-bin" not in request.headers
    return "Flask Dockerized"


@app.route("/has-span-context-redirect")
def has_span_context_redirect():
    assert "x-ot-span-context" in request.headers
    return "", 301


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port="5001")
