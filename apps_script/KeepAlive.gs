/**
 * 5-minute Keepalive monitor for Render Free (trading-desk-24x7.onrender.com).
 * Wrapped with retry + try/catch so transient DNS/network hiccups never fail the trigger.
 */
function pingRenderKeepAlive() {
  var url = "https://trading-desk-24x7.onrender.com/api/health";
  var maxAttempts = 2;
  for (var attempt = 1; attempt <= maxAttempts; attempt++) {
    try {
      var res = UrlFetchApp.fetch(url, {
        muteHttpExceptions: true,
        followRedirects: true,
      });
      var code = res.getResponseCode();
      Logger.log("Render keepalive HTTP " + code + " (attempt " + attempt + "): " + res.getContentText());
      if (code >= 200 && code < 500) {
        return;
      }
    } catch (err) {
      Logger.log("Render keepalive transient error (attempt " + attempt + "): " + err);
    }
    if (attempt < maxAttempts) {
      Utilities.sleep(1500);
    }
  }
}
