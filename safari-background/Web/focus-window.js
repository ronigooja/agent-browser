"use strict";

if (window === window.top) {
  window.addEventListener("load", () => {
    browser.runtime.sendMessage("focus_window_loaded").catch(() => {});
  }, {once: true});
}
