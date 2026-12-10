#include <opentracing/propagation.h>
#include <opentracing/tracer.h>
#include "utility.h"
using opentracing::expected;
using opentracing::make_unexpected;
using opentracing::string_view;

extern "C" {
#include <nginx.h>
#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>
}

namespace ngx_opentracing {
//------------------------------------------------------------------------------
// NgxHeaderCarrierReader
//------------------------------------------------------------------------------
namespace {
class NgxHeaderCarrierReader : public opentracing::HTTPHeadersReader {
 public:
  explicit NgxHeaderCarrierReader(const ngx_http_request_t *request)
      : request_{request} {}

  expected<void> ForeachKey(
      std::function<expected<void>(string_view, string_view)> f)
      const override {
    expected<void> result;
    for_each<ngx_table_elt_t>(
        request_->headers_in.headers, [&](const ngx_table_elt_t &header) {
          if (!result) return;
          auto key = string_view{reinterpret_cast<char *>(header.lowcase_key),
                                 header.key.len};
          auto value = string_view{reinterpret_cast<char *>(header.value.data),
                                   header.value.len};
          result = f(key, value);
        });
    return result;
  }

 private:
  const ngx_http_request_t *request_;
};
}  // namespace

//------------------------------------------------------------------------------
// extract_span_context
//------------------------------------------------------------------------------
std::unique_ptr<opentracing::SpanContext> extract_span_context(
    const opentracing::Tracer &tracer, const ngx_http_request_t *request) {
  auto carrier_reader = NgxHeaderCarrierReader{request};
  auto span_context_maybe = tracer.Extract(carrier_reader);
  if (!span_context_maybe) {
    auto error = span_context_maybe.error();
    if (error == opentracing::key_not_found_error) {
      // Some tracers signal "no incoming context" with this error instead
      // of a successful empty result. That is normal (e.g. health
      // checks), so keep it at debug level to avoid log spam.
      ngx_log_debug2(NGX_LOG_DEBUG_HTTP, request->connection->log, 0,
                     "no opentracing span context in request %p: %s", request,
                     error.message().c_str());
    } else {
      // Anything else (corrupted header, tracer failure) breaks the
      // incoming trace link and must stay visible in the error log.
      ngx_log_error(
          NGX_LOG_ERR, request->connection->log, 0,
          "failed to extract an opentracing span context from request %p: %s",
          request, error.message().c_str());
    }
    return nullptr;
  }
  auto context = std::move(*span_context_maybe);
  if (context) {
    ngx_log_debug1(NGX_LOG_DEBUG_HTTP, request->connection->log, 0,
                   "extracted opentracing span context from request %p",
                   request);
  }
  // A successful null result means the request carries no context; that
  // is normal and needs no log line.
  return context;
}
}  // namespace ngx_opentracing
