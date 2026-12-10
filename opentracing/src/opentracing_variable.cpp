#include "opentracing_variable.h"

#include "opentracing_context.h"
#include "utility.h"

#include <opentracing/string_view.h>

#include <algorithm>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <stdexcept>

extern "C" {
extern ngx_module_t ngx_http_opentracing_module;
}

namespace ngx_opentracing {
//------------------------------------------------------------------------------
// opentracing_context_variable_name
//------------------------------------------------------------------------------
const opentracing::string_view opentracing_context_variable_name{
    "opentracing_context_"};

//------------------------------------------------------------------------------
// opentracing_binary_context_variable_name
//------------------------------------------------------------------------------
static const opentracing::string_view opentracing_binary_context_variable_name{
    "opentracing_binary_context"};

//------------------------------------------------------------------------------
// find_opentracing_context
//------------------------------------------------------------------------------
// Finds the context for a request, walking up the immediate-parent chain
// for subrequests. Genuine subrequests (auth_request, cache background
// updates, Lua captures) have their own request struct and pool, so an
// ancestor's context is not reachable via get_opentracing_context alone;
// variable expansion should still see the nearest traced ancestor's
// context. Following `parent` (not `main`) also visits intermediate
// traced subrequests. The main request's parent is null.
static OpenTracingContext* find_opentracing_context(
    ngx_http_request_t* request) {
  // An explicit `opentracing off` for this request opts out of tracing,
  // so do not fall back to an ancestor's trace. Untraced subrequests with
  // tracing on (e.g. log_subrequest off) have enable set and still fall back.
  auto* loc_conf = static_cast<opentracing_loc_conf_t*>(
      ngx_http_get_module_loc_conf(request, ngx_http_opentracing_module));
  if (loc_conf != nullptr && loc_conf->enable == 0) return nullptr;

  for (auto* r = request; r != nullptr; r = r->parent) {
    if (auto* context = get_opentracing_context(r)) return context;
  }
  return nullptr;
}

//------------------------------------------------------------------------------
// expand_opentracing_context
//------------------------------------------------------------------------------
// Extracts the key specified by the variable's suffix and expands to the
// corresponding value of the active span context.
//
// See propagate_opentracing_context
static ngx_int_t expand_opentracing_context_variable(
    ngx_http_request_t* request, ngx_http_variable_value_t* variable_value,
    uintptr_t data) noexcept try {
  auto variable_name = to_string_view(*reinterpret_cast<ngx_str_t*>(data));
  auto prefix_length = opentracing_context_variable_name.size();

  opentracing::string_view key{variable_name.data() + prefix_length,
                               variable_name.size() - prefix_length};

  auto context = find_opentracing_context(request);
  // Context can be null if opentracing is set to off. Expand to an empty
  // value instead of failing the request, like a missing key below.
  if (context == nullptr) {
    ngx_log_debug2(
        NGX_LOG_DEBUG_EVENT, request->connection->log, 0,
        "expanding %V to empty: no OpenTracingContext attached to request "
        "%p",
        data, request);
    variable_value->len = 0;
    variable_value->valid = 1;
    variable_value->no_cacheable = 1;
    variable_value->not_found = 0;
    variable_value->data = nullptr;
    return NGX_OK;
  }

  auto span_context_value = context->lookup_span_context_value(request, key);

  variable_value->len = span_context_value.len;
  variable_value->valid = 1;
  variable_value->no_cacheable = 1;
  variable_value->not_found = 0;
  variable_value->data = span_context_value.data;

  return NGX_OK;
} catch (const std::exception& e) {
  ngx_log_error(NGX_LOG_ERR, request->connection->log, 0,
                "failed to expand %V"
                " for request %p: %s",
                data, request, e.what());
  return NGX_ERROR;
}

//------------------------------------------------------------------------------
// expand_opentracing_binary_context_variable
//------------------------------------------------------------------------------
static ngx_int_t expand_opentracing_binary_context_variable(
    ngx_http_request_t* request, ngx_http_variable_value_t* variable_value,
    uintptr_t data) noexcept try {
  auto context = find_opentracing_context(request);
  if (context == nullptr) {
    // No tracing for this request: expand to an empty value instead of
    // failing the request (see expand_opentracing_context_variable).
    variable_value->len = 0;
    variable_value->valid = 1;
    variable_value->no_cacheable = 1;
    variable_value->not_found = 0;
    variable_value->data = nullptr;
    return NGX_OK;
  }
  auto binary_context = context->get_binary_context(request);
  variable_value->len = binary_context.len;
  variable_value->valid = 1;
  variable_value->no_cacheable = 1;
  variable_value->not_found = 0;
  variable_value->data = binary_context.data;

  return NGX_OK;
} catch (const std::exception& e) {
  ngx_log_error(NGX_LOG_ERR, request->connection->log, 0,
                "failed to expand %s"
                " for request %p: %s",
                opentracing_binary_context_variable_name.data(), request,
                e.what());
  return NGX_ERROR;
}

//------------------------------------------------------------------------------
// add_variables
//------------------------------------------------------------------------------
ngx_int_t add_variables(ngx_conf_t* cf) noexcept {
  auto opentracing_context = to_ngx_str(opentracing_context_variable_name);
  auto opentracing_context_var = ngx_http_add_variable(
      cf, &opentracing_context,
      NGX_HTTP_VAR_NOCACHEABLE | NGX_HTTP_VAR_NOHASH | NGX_HTTP_VAR_PREFIX);
  if (opentracing_context_var == nullptr) {
    ngx_log_error(NGX_LOG_ERR, cf->log, 0, "Failed to add variable: %V",
                  &opentracing_context);
    return NGX_ERROR;
  }
  opentracing_context_var->get_handler = expand_opentracing_context_variable;
  opentracing_context_var->data = 0;

  auto opentracing_binary_context =
      to_ngx_str(opentracing_binary_context_variable_name);
  auto opentracing_binary_context_var = ngx_http_add_variable(
      cf, &opentracing_binary_context, NGX_HTTP_VAR_NOCACHEABLE);
  if (opentracing_binary_context_var == nullptr) {
    ngx_log_error(NGX_LOG_ERR, cf->log, 0, "Failed to add variable: %V",
                  &opentracing_binary_context);
    return NGX_ERROR;
  }

  opentracing_binary_context_var->get_handler =
      expand_opentracing_binary_context_variable;
  opentracing_binary_context_var->data = 0;

  return NGX_OK;
}
}  // namespace ngx_opentracing
