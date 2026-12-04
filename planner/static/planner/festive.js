/* Holiday decorations: falling snow and a string of lights. Only loaded Dec 1 - Jan 6
   (see festive_season in context_processors.py), and only shown while <html> has "festive". */
(function () {
  var root = document.documentElement;
  var still = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var snow, lights;

  function makeLights() {
    var strip = document.createElement("div");
    strip.className = "festive-lights";
    strip.setAttribute("aria-hidden", "true");
    var count = Math.ceil(Math.max(window.innerWidth, 1200) / 46) + 1;
    var colors = ["red", "gold", "green", "blue"];
    for (var i = 0; i < count; i++) {
      var bulb = document.createElement("i");
      bulb.className = colors[i % colors.length];
      bulb.style.left = (i * 46 + 12) + "px";
      bulb.style.animationDelay = (i % 7) * 0.37 + "s";
      strip.appendChild(bulb);
    }
    return strip;
  }

  function makeSnow() {
    var box = document.createElement("div");
    box.className = "festive-snow";
    box.setAttribute("aria-hidden", "true");
    var flakes = window.innerWidth < 600 ? 22 : 40;
    for (var i = 0; i < flakes; i++) {
      var flake = document.createElement("i");
      var size = 4 + Math.random() * 6;
      flake.style.left = Math.random() * 100 + "vw";
      flake.style.width = flake.style.height = size + "px";
      flake.style.opacity = (0.45 + Math.random() * 0.5).toFixed(2);
      flake.style.animationDuration = (9 + Math.random() * 10).toFixed(1) + "s, " + (3 + Math.random() * 3).toFixed(1) + "s";
      flake.style.animationDelay = (-Math.random() * 18).toFixed(1) + "s, 0s";
      box.appendChild(flake);
    }
    return box;
  }

  function update() {
    var on = root.classList.contains("festive");
    if (on) {
      if (!lights) { lights = makeLights(); document.body.appendChild(lights); }
      if (!snow && !still) { snow = makeSnow(); document.body.appendChild(snow); }
    } else {
      if (lights) { lights.remove(); lights = null; }
      if (snow) { snow.remove(); snow = null; }
    }
    document.querySelectorAll("[data-festive-toggle]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(on));
      b.title = on ? "Holiday decorations: on (click to turn off)" : "Holiday decorations: off (click to turn on)";
    });
    document.querySelectorAll("[data-festive-switch]").forEach(function (s) { s.checked = on; });
  }

  document.addEventListener("click", function (e) {
    var button = e.target.closest && e.target.closest("[data-festive-toggle]");
    if (button && window.setFestive) window.setFestive(!root.classList.contains("festive"));
  });
  document.addEventListener("change", function (e) {
    if (e.target.matches && e.target.matches("[data-festive-switch]") && window.setFestive) window.setFestive(e.target.checked);
  });
  document.addEventListener("festivechange", update);
  update();
})();
