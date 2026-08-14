CTFd._internal.challenge.data = undefined;

CTFd._internal.challenge.renderer = null;

CTFd._internal.challenge.preRender = function() {};

CTFd._internal.challenge.render = null;

CTFd._internal.challenge.postRender = function() {
  document.querySelectorAll(".swarm-instance-panel").forEach(function (panel) {
    if (panel.dataset.swarmInitialized) return;
    panel.dataset.swarmInitialized = "true";

    var challengeId = panel.dataset.challengeId;
    var spawnBtn = panel.querySelector(".swarm-spawn-btn");
    var stopBtn = panel.querySelector(".swarm-stop-btn");
    var statusEl = panel.querySelector(".swarm-status");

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

    function renderInstance(info) {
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

    function refreshStatus() {
      swarmRequest("/swarm/status/" + challengeId, "GET").then(function (data) {
        renderInstance(data.instance);
      });
    }

    spawnBtn.addEventListener("click", function () {
      spawnBtn.disabled = true;
      swarmRequest("/swarm/spawn/" + challengeId, "POST")
        .then(function (data) {
          renderInstance(data.instance);
        })
        .finally(function () {
          spawnBtn.disabled = false;
        });
    });

    stopBtn.addEventListener("click", function () {
      stopBtn.disabled = true;
      swarmRequest("/swarm/stop/" + challengeId, "POST")
        .then(function () {
          renderInstance(null);
        })
        .finally(function () {
          stopBtn.disabled = false;
        });
    });

    refreshStatus();
  });
};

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
