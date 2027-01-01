package com.realminute.android

import org.json.JSONObject

object BridgeShim {
    fun script(serverOrigin: String): String {
        val quoted = JSONObject.quote(serverOrigin)
        return """
(function () {
  var allowedOrigin = $quoted;
  var host = window.realminuteNativeHost;
  if (!host || window.location.origin !== allowedOrigin || window.top !== window) return;
  var routes = new Map();
  var sequence = 0;
  host.onmessage = function (event) {
    var detail = JSON.parse(event.data);
    if (detail.routeId) {
      var done = routes.get(detail.routeId);
      if (done) done(detail.result);
      return;
    }
    window.dispatchEvent(new CustomEvent("realminute-native-reply", {detail: detail}));
  };
  window.webkit = window.webkit || {};
  window.webkit.messageHandlers = window.webkit.messageHandlers || {};
  window.webkit.messageHandlers.realminuteNative = {
    postMessage: function (body) {
      host.postMessage(JSON.stringify(body));
    }
  };
  window.webkit.messageHandlers.realminuteNotifications = {
    postMessage: function (body) {
      return new Promise(function (resolve) {
        var id = ++sequence;
        var timer = setTimeout(function () { done(null); }, 10000);
        function done(result) {
          clearTimeout(timer);
          routes.delete(id);
          resolve(result);
        }
        routes.set(id, done);
        host.postMessage(JSON.stringify({routeId: id, route: body}));
      });
    }
  };
})();
""".trimIndent()
    }
}
