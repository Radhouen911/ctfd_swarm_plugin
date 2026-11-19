CTFd._internal.challenge.data = undefined;

CTFd._internal.challenge.renderer = null;

CTFd._internal.challenge.preRender = function() {};

CTFd._internal.challenge.render = null;

CTFd._internal.challenge.postRender = function() {};

// Not using CTFd._internal.challenge.postRender for the Spawn/Stop wiring:
// this CTFd version's actual modal rendering runs through an Alpine.js
// component, and postRender is never called from there (confirmed by
// grepping the bundled frontend JS - no reference to postRender/preRender
// at all). Event delegation on document works regardless of how or when
// CTFd renders the modal, since it doesn't depend on CTFd calling
// anything of ours.

// Kept across re-runs of this file (see the guard below), so a countdown started
// by an earlier open can still be stopped.
var swarmTimers = window.swarmTimers || (window.swarmTimers = {});

function swarmRequest(path, method) {
  return fetch(window.init.urlRoot + path, {
    method: method,
    credentials: "same-origin",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "CSRF-Token": window.init.csrfNonce,
    },
  }).then(function (response) {
    return response.text().then(function (body) {
      var data;
      try {
        data = body ? JSON.parse(body) : {};
      } catch (error) {
        data = {};
      }

      if (!response.ok) {
        return {
          success: false,
          error: data.error || data.message ||
            "The server could not complete the request.",
          retry_after: data.retry_after,
          status: response.status,
        };
      }

      return data;
    });
  });
}

function swarmFormatRemaining(secondsLeft) {
  if (secondsLeft <= 0) return "expired";
  var m = Math.floor(secondsLeft / 60);
  var s = secondsLeft % 60;
  return m + ":" + (s < 10 ? "0" : "") + s;
}

function swarmStopCountdown(challengeId) {
  if (swarmTimers[challengeId]) {
    clearInterval(swarmTimers[challengeId]);
    delete swarmTimers[challengeId];
  }
}

function swarmStartCountdown(panel, challengeId, expiresAt) {
  swarmStopCountdown(challengeId);
  var countdownEl = panel.querySelector(".swarm-countdown");

  function tick() {
    var secondsLeft = Math.round(expiresAt - Date.now() / 1000);
    countdownEl.textContent = swarmFormatRemaining(secondsLeft);
    if (secondsLeft <= 0) {
      swarmStopCountdown(challengeId);
    }
  }

  tick();
  swarmTimers[challengeId] = setInterval(tick, 1000);
}

function swarmShowError(panel, message) {
  var errorEl = panel.querySelector(".swarm-error");
  errorEl.textContent = message;
  errorEl.classList.remove("d-none");
}

function swarmClearError(panel) {
  var errorEl = panel.querySelector(".swarm-error");
  errorEl.classList.add("d-none");
}

function swarmRenderInstance(panel, info) {
  var challengeId = panel.dataset.challengeId;
  var spawnBtn = panel.querySelector(".swarm-spawn-btn");
  var runningEl = panel.querySelector(".swarm-running");
  var linkEl = panel.querySelector(".swarm-link");

  swarmClearError(panel);

  if (!info) {
    swarmStopCountdown(challengeId);
    spawnBtn.classList.remove("d-none");
    runningEl.classList.add("d-none");
    return;
  }

  spawnBtn.classList.add("d-none");
  runningEl.classList.remove("d-none");
  var scheme = info.scheme || "http";
  var defaultPort = scheme === "https" ? "443" : "80";
  var portSuffix = info.port && info.port !== defaultPort ? ":" + info.port : "";
  linkEl.href = scheme + "://" + info.subdomain + portSuffix + "/";
  linkEl.textContent = info.subdomain + portSuffix;
  swarmStartCountdown(panel, challengeId, info.expires_at);
}

function swarmRefreshStatus(panel) {
  var challengeId = panel.dataset.challengeId;
  swarmRequest("/swarm/status/" + challengeId, "GET").then(function (data) {
    if (data.success) {
      swarmRenderInstance(panel, data.instance);
    } else {
      swarmShowError(panel, data.error || "Could not load challenge status.");
    }
  }).catch(function () {
    swarmShowError(panel, "Could not contact the challenge service. Please try again.");
  });
}

// CTFd's theme runs this file again every time a challenge opens: it removes
// the old <script> tag and inserts a new one. Removing the tag does not remove
// the listeners its code added, so without this guard every open stacked
// another click handler, and one Spawn click sent one POST per earlier open
// (6 opens: 6 POSTs, the 6th rate limited). Register them once per page. The
// CTFd._internal.challenge assignments above stay outside the guard, because
// the theme resets that object on each open.
if (!window.swarmViewWired) {
  window.swarmViewWired = true;

  document.addEventListener("click", function (event) {
    var spawnBtn = event.target.closest(".swarm-spawn-btn");
    if (spawnBtn) {
      var panel = spawnBtn.closest(".swarm-instance-panel");
      var challengeId = panel.dataset.challengeId;
      spawnBtn.disabled = true;
      swarmRequest("/swarm/spawn/" + challengeId, "POST")
        .then(function (data) {
          if (data.success) {
            swarmRenderInstance(panel, data.instance);
          } else {
            // CTFd's own @ratelimit decorator returns {code, message}, not
            // our {success, error} shape - check for it explicitly so a
            // spam-clicked spawn shows the real "too many requests" text
            // instead of a generic fallback.
            swarmShowError(panel, data.error || data.message || "Failed to spawn instance.");
          }
        })
        .catch(function () {
          swarmShowError(panel, "Could not contact the challenge service. Please try again.");
        })
        .finally(function () {
          spawnBtn.disabled = false;
        });
      return;
    }

    var stopBtn = event.target.closest(".swarm-stop-btn");
    if (stopBtn) {
      var panel = stopBtn.closest(".swarm-instance-panel");
      var challengeId = panel.dataset.challengeId;
      stopBtn.disabled = true;
      swarmRequest("/swarm/stop/" + challengeId, "POST")
        .then(function (data) {
          if (data.success) {
            swarmRenderInstance(panel, null);
          } else {
            swarmShowError(panel, data.error || data.message || "Failed to stop instance.");
          }
        })
        .catch(function () {
          swarmShowError(panel, "Could not contact the challenge service. Please try again.");
        })
        .finally(function () {
          stopBtn.disabled = false;
        });
      return;
    }
  });

  // The panel exists in the DOM as soon as the challenge modal's HTML is
  // inserted, regardless of Alpine's own init timing, so a MutationObserver
  // watching for it appearing/disappearing is a reliable way to trigger the
  // initial status check (and stop the countdown timer on close) without
  // depending on any CTFd-specific lifecycle hook.
  new MutationObserver(function (mutations) {
    mutations.forEach(function (mutation) {
      mutation.addedNodes.forEach(function (node) {
        if (node.nodeType !== 1) return;
        var panels = node.classList && node.classList.contains("swarm-instance-panel")
          ? [node]
          : node.querySelectorAll
          ? node.querySelectorAll(".swarm-instance-panel")
          : [];
        panels.forEach(function (panel) {
          if (panel.dataset.swarmStatusChecked) return;
          panel.dataset.swarmStatusChecked = "true";
          swarmRefreshStatus(panel);
        });
      });

      mutation.removedNodes.forEach(function (node) {
        if (node.nodeType !== 1) return;
        var panels = node.classList && node.classList.contains("swarm-instance-panel")
          ? [node]
          : node.querySelectorAll
          ? node.querySelectorAll(".swarm-instance-panel")
          : [];
        panels.forEach(function (panel) {
          swarmStopCountdown(panel.dataset.challengeId);
        });
      });
    });
  }).observe(document.body, { childList: true, subtree: true });
}

CTFd._internal.challenge.submit = function(preview) {
  var challenge_id = parseInt(CTFd.lib.$("#challenge-id").val());
  var submission = CTFd.lib.$("#challenge-input").val();

  var body = {
    challenge_id: challenge_id,
    submission: submission
  };
  var params = {};
  if (preview) {
    params["preview"] = true;
  }

  return CTFd.api.post_challenge_attempt(params, body).then(function(response) {
    if (response.status === 429) {
      // User was ratelimited but process response
      return response;
    }
    if (response.status === 403) {
      // User is not logged in or CTF is paused.
      return response;
    }
    return response;
  });
};
