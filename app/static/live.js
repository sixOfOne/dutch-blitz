// Live score updates for the game page.
//
// The server keeps a Server-Sent Events stream open at /games/<id>/events and
// sends a "version" message: a short fingerprint of the game. Every message
// is compared with the version this page was drawn with (data-version).
//
//   same version      -> nothing to do. This also covers the person who just
//                        saved: their redirect draws the page with the new
//                        version, so nothing looks different to them.
//   different version -> the game changed. If nobody is typing in the score
//                        boxes the page reloads. If someone is, a banner
//                        offers a refresh instead, so typed numbers are never
//                        thrown away.
//
// A dropped stream (tunnel, phone asleep, deploy) is reopened with backoff.
// The first message of every new stream is the current version, so anything
// missed while disconnected is caught up on.
(function () {
  var root = document.querySelector("[data-live]");
  if (!root || !window.EventSource) {
    return;
  }
  var gameId = root.getAttribute("data-game-id") || "";
  if (!/^[0-9]+$/.test(gameId)) {
    return;
  }
  var gamePath = "/games/" + gameId;
  var eventsUrl = gamePath + "/events";
  var known = root.getAttribute("data-version");
  var editing = root.hasAttribute("data-editing");
  var status = root.querySelector("[data-live-status]");

  var TYPING_GRACE_MS = 5000;
  var SUBMIT_GRACE_MS = 10000;
  var SILENCE_MS = 40000;
  var STALE_ON_RETURN_MS = 20000;
  var RELOAD_LIMIT = 3;
  var RELOAD_WINDOW_MS = 30000;
  var SCROLL_KEY = "dutch-blitz-scroll-" + gameId;

  var source = null;
  var retryTimer = null;
  var retryDelay = 1000;
  var lastHeard = 0;
  var lastTyped = 0;
  var submittedAt = 0;
  var leaving = false;
  var gone = false;

  var scoreInputs = function () {
    return document.querySelectorAll("[data-dutch], [data-blitz]");
  };

  var renameInputs = function () {
    return document.querySelectorAll("[data-rename-name]");
  };

  var renameInProgress = function () {
    var busy = false;
    renameInputs().forEach(function (input) {
      var details = input.closest("details");
      if (input === document.activeElement || (details && details.open)) {
        busy = true;
      }
    });
    return busy;
  };

  // True when reloading could lose something: a number in a score box, a
  // score box with the cursor in it, a rename being typed, a recent
  // keystroke, or a save in flight.
  var isBusy = function () {
    var now = Date.now();
    if (editing || now - submittedAt < SUBMIT_GRACE_MS || now - lastTyped < TYPING_GRACE_MS) {
      return true;
    }
    if (renameInProgress()) {
      return true;
    }
    var busy = false;
    scoreInputs().forEach(function (input) {
      if (input.value.trim() !== "" || input === document.activeElement) {
        busy = true;
      }
    });
    return busy;
  };

  var hasTypedNumbers = function () {
    var typed = false;
    scoreInputs().forEach(function (input) {
      if (input.value.trim() !== "") {
        typed = true;
      }
    });
    return typed;
  };

  var renewSession = function () {
    var renew = window.__dutchBlitzRefreshSession;
    if (typeof renew !== "function") {
      return Promise.resolve();
    }
    var timeout = new Promise(function (resolve) {
      window.setTimeout(resolve, 4000);
    });
    return Promise.race([Promise.resolve(renew()).catch(function () {}), timeout]);
  };

  // Leave for the game page with a fresh sign-in cookie. replace() and not
  // reload(): this page may be the answer to a POST, and reload would send
  // that POST again.
  var goToGame = function (keepScroll) {
    if (leaving) {
      return;
    }
    leaving = true;
    closeSource();
    if (keepScroll) {
      try {
        sessionStorage.setItem(SCROLL_KEY, String(Math.round(window.scrollY)));
      } catch (error) {
        /* Private mode. The page just starts at the top. */
      }
    }
    renewSession().then(function () {
      window.location.replace(gamePath);
    });
  };

  // A page that reloads again and again (a bug, or two tabs fighting) must
  // stop and show the banner instead.
  var mayAutoReload = function () {
    try {
      var now = Date.now();
      var recent = JSON.parse(sessionStorage.getItem("dutch-blitz-reloads") || "[]").filter(
        function (when) {
          return now - when < RELOAD_WINDOW_MS;
        }
      );
      if (recent.length >= RELOAD_LIMIT) {
        return false;
      }
      recent.push(now);
      sessionStorage.setItem("dutch-blitz-reloads", JSON.stringify(recent));
    } catch (error) {
      /* Storage is off. Allow it. */
    }
    return true;
  };

  var restoreScroll = function () {
    try {
      var saved = sessionStorage.getItem(SCROLL_KEY);
      if (saved === null) {
        return;
      }
      sessionStorage.removeItem(SCROLL_KEY);
      var y = Number(saved);
      if (isFinite(y) && y > 0) {
        window.scrollTo(0, y);
      }
    } catch (error) {
      /* Nothing to restore. */
    }
  };

  var clearBanner = function () {
    if (status) {
      status.textContent = "";
    }
    document.body.classList.remove("has-live-banner");
  };

  var showBanner = function (message, label, onClick) {
    if (!status) {
      return;
    }
    status.textContent = "";
    var banner = document.createElement("div");
    banner.className = "live-banner";
    var text = document.createElement("p");
    text.className = "live-text";
    text.textContent = message;
    var button = document.createElement("button");
    button.type = "button";
    button.className = "live-refresh";
    button.textContent = label;
    button.addEventListener("click", onClick);
    banner.appendChild(text);
    banner.appendChild(button);
    status.appendChild(banner);
    document.body.classList.add("has-live-banner");
  };

  var showUpdated = function () {
    var message = hasTypedNumbers()
      ? "Scores were updated. The numbers you typed are still here until you refresh."
      : "Scores were updated.";
    showBanner(message, "Refresh", function () {
      goToGame(false);
    });
  };

  var onVersion = function (version) {
    lastHeard = Date.now();
    retryDelay = 1000;
    if (!version || leaving) {
      return;
    }
    if (version === known) {
      // Nothing new, or the game went back to what this page already shows.
      clearBanner();
      return;
    }
    if (isBusy() || !mayAutoReload()) {
      showUpdated();
      return;
    }
    goToGame(true);
  };

  function closeSource() {
    if (source) {
      source.close();
      source = null;
    }
  }

  function scheduleReconnect() {
    if (retryTimer !== null || leaving || gone) {
      return;
    }
    var wait = retryDelay * (0.75 + Math.random() * 0.5);
    retryDelay = Math.min(retryDelay * 2, 30000);
    retryTimer = window.setTimeout(function () {
      retryTimer = null;
      connect();
    }, wait);
  }

  function connect() {
    if (leaving || gone) {
      return;
    }
    closeSource();
    // The sign-in cookie lasts a minute. Renew it so a reconnect after a long
    // sleep is not turned away as signed out.
    renewSession().then(function () {
      if (leaving || gone || source) {
        return;
      }
      lastHeard = Date.now();
      var stream = new EventSource(eventsUrl);
      source = stream;
      stream.addEventListener("version", function (event) {
        onVersion(event.data);
      });
      stream.addEventListener("reconnect", function () {
        closeSource();
        connect();
      });
      stream.addEventListener("gone", function () {
        gone = true;
        closeSource();
        showBanner("You no longer have a seat in this game.", "Go to games", function () {
          window.location.assign("/");
        });
      });
      // The browser would retry by itself, but a rejected request (signed out,
      // too many streams) ends it for good. Doing the retry ourselves covers both.
      stream.addEventListener("error", function () {
        closeSource();
        scheduleReconnect();
      });
    });
  }

  document.addEventListener("input", function (event) {
    if (
      event.target &&
      event.target.matches &&
      event.target.matches("[data-dutch], [data-blitz], [data-rename-name]")
    ) {
      lastTyped = Date.now();
    }
  });
  document.addEventListener("submit", function () {
    submittedAt = Date.now();
  });

  var reconnectIfStale = function () {
    if (leaving || gone) {
      return;
    }
    var quiet = Date.now() - lastHeard;
    if (!source || source.readyState !== 1 || quiet > STALE_ON_RETURN_MS) {
      closeSource();
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer);
        retryTimer = null;
      }
      retryDelay = 1000;
      connect();
    }
  };
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") {
      reconnectIfStale();
    }
  });
  window.addEventListener("online", reconnectIfStale);
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) {
      reconnectIfStale();
    }
  });
  window.addEventListener("pagehide", closeSource);

  // A heartbeat arrives every 15 seconds. Silence means a dead connection
  // that never reported an error, which happens after a phone sleeps.
  window.setInterval(function () {
    if (source && Date.now() - lastHeard > SILENCE_MS) {
      closeSource();
      scheduleReconnect();
    }
  }, 10000);

  restoreScroll();
  connect();
})();
