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
    return response.json();
  });
}

function swarmRenderInstance(panel, info) {
  var spawnBtn = panel.querySelector(".swarm-spawn-btn");
  var stopBtn = panel.querySelector(".swarm-stop-btn");
  var statusEl = panel.querySelector(".swarm-status");

  if (!info) {
    spawnBtn.style.display = "";
    stopBtn.style.display = "none";
    statusEl.textContent = "";
    return;
  }
  spawnBtn.style.display = "none";
  stopBtn.style.display = "";
  var expires = new Date(info.expires_at * 1000).toLocaleTimeString();
  statusEl.innerHTML =
    "Status: " + info.status + "<br>" +
    "URL: <a href=\"http://" + info.subdomain + "\" target=\"_blank\">" + info.subdomain + "</a><br>" +
    "Expires: " + expires;
}

function swarmRefreshStatus(panel) {
  var challengeId = panel.dataset.challengeId;
  swarmRequest("/swarm/status/" + challengeId, "GET").then(function (data) {
    swarmRenderInstance(panel, data.instance);
  });
}

document.addEventListener("click", function (event) {
  var spawnBtn = event.target.closest(".swarm-spawn-btn");
  if (spawnBtn) {
    var panel = spawnBtn.closest(".swarm-instance-panel");
    var challengeId = panel.dataset.challengeId;
    spawnBtn.disabled = true;
    swarmRequest("/swarm/spawn/" + challengeId, "POST")
      .then(function (data) {
        swarmRenderInstance(panel, data.instance);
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
      .then(function () {
        swarmRenderInstance(panel, null);
      })
      .finally(function () {
        stopBtn.disabled = false;
      });
    return;
  }
});

// The panel exists in the DOM as soon as the challenge modal's HTML is
// inserted, regardless of Alpine's own init timing, so a MutationObserver
// watching for it appearing is a reliable way to trigger the initial
// status check without depending on any CTFd-specific lifecycle hook.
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
  });
}).observe(document.body, { childList: true, subtree: true });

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
