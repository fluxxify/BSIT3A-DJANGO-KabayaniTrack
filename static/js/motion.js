/* Management-console motion helpers.
 *
 * These are progressive enhancements: every value is already rendered by the
 * server, so the page stays correct when this file does not load.  The saved
 * row id crosses the reload through sessionStorage; nothing is stored beyond
 * the next page view.
 */
(function () {
  'use strict';

  var FLASH_KEY = 'kt:flash-row';
  var ALERT_KEY = 'kt:alerts-seen';
  var ALERT_LIMIT = 3;
  var reduceMotion = Boolean(
    window.matchMedia
      && window.matchMedia('(prefers-reduced-motion: reduce)').matches
  );

  function formatNumber(value) {
    // Match the server-rendered digits exactly (Django prints plain integers).
    return String(value);
  }

  function countUp(node) {
    var target = parseInt(node.getAttribute('data-count'), 10);
    if (!isFinite(target)) return;

    if (reduceMotion || target === 0) {
      node.textContent = formatNumber(target);
      return;
    }

    var duration = 900;
    var start = null;

    function step(timestamp) {
      if (start === null) start = timestamp;
      var progress = Math.min((timestamp - start) / duration, 1);
      // easeOutExpo: jumps fast, then settles on the exact server value.
      var eased = progress === 1 ? 1 : 1 - Math.pow(2, -10 * progress);
      node.textContent = formatNumber(Math.round(target * eased));
      if (progress < 1) {
        window.requestAnimationFrame(step);
      } else {
        node.textContent = formatNumber(target);
      }
    }

    window.requestAnimationFrame(step);
  }

  function initCounts() {
    var nodes = document.querySelectorAll('[data-count]');
    if (!nodes.length) return;

    if (!('IntersectionObserver' in window)) {
      Array.prototype.forEach.call(nodes, countUp);
      return;
    }

    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        observer.unobserve(entry.target);
        countUp(entry.target);
      });
    }, { threshold: 0.35 });

    Array.prototype.forEach.call(nodes, function (node) {
      observer.observe(node);
    });
  }

  function flashSavedRow() {
    var id;
    try {
      id = window.sessionStorage.getItem(FLASH_KEY);
      if (id) window.sessionStorage.removeItem(FLASH_KEY);
    } catch (error) {
      return;
    }
    if (!id || !/^\d+$/.test(id)) return;

    var selector = '[data-row-id="' + id + '"], ' +
      '[data-card-row-id="' + id + '"]';
    var node = document.querySelector(selector);
    if (node) node.classList.add('dh-row-saved');
  }

  /* Alerts that arrived since this tab last opened the page slide in once.
   * The baseline lives in sessionStorage, so a fresh tab stays quiet and a
   * reload does not replay the cue.  Capped at ALERT_LIMIT to avoid a wave. */
  function initAlertArrivals() {
    var nodes = document.querySelectorAll('[data-alert-created]');
    if (!nodes.length) return;

    var seen;
    try {
      seen = window.sessionStorage.getItem(ALERT_KEY);
    } catch (error) {
      return; /* Private mode: no baseline, so no cue. */
    }

    var seenAt = seen ? Date.parse(seen) : NaN;
    var newest = null;
    var arrivals = [];

    Array.prototype.forEach.call(nodes, function (node) {
      var stamp = Date.parse(node.getAttribute('data-alert-created'));
      if (isNaN(stamp)) return;
      if (newest === null || stamp > newest) newest = stamp;
      if (!isNaN(seenAt) && stamp > seenAt) arrivals.push(node);
    });

    if (!isNaN(seenAt)) {
      arrivals
        .sort(function (a, b) {
          return Date.parse(b.getAttribute('data-alert-created'))
            - Date.parse(a.getAttribute('data-alert-created'));
        })
        .slice(0, ALERT_LIMIT)
        .forEach(function (node) { node.classList.add('dh-alert-new'); });
    }

    try {
      if (newest !== null) {
        window.sessionStorage.setItem(ALERT_KEY, new Date(newest).toISOString());
      }
    } catch (error) {
      /* Ignore: the cue is optional. */
    }
  }

  function loadingBar() {
    return document.getElementById('dhLoadingBar');
  }

  window.dhLoading = {
    show: function () {
      var node = loadingBar();
      if (node) node.hidden = false;
    },
    hide: function () {
      var node = loadingBar();
      if (node) node.hidden = true;
    },
  };

  window.dhFlashRow = function (id) {
    try {
      window.sessionStorage.setItem(FLASH_KEY, String(id));
    } catch (error) {
      /* Private mode: skip the flash; the reload still shows the new data. */
    }
  };

  function init() {
    initCounts();
    flashSavedRow();
    initAlertArrivals();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
