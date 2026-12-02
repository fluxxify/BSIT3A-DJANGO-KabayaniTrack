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
  var AUDIT_KEY = 'kt:audit-seen';
  var AUDIT_LIMIT = 5;

  /* Save-Data is set by browsers on metered or slow links.  Treat it like a
   * request for less motion: the OFW portal is often opened exactly there. */
  var connection = navigator.connection
    || navigator.mozConnection
    || navigator.webkitConnection;
  var dataSaver = Boolean(connection && connection.saveData);
  var reduceMotion = dataSaver || Boolean(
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

  /* Flag the newest entries that appeared since this tab last opened the
   * list.  The baseline lives in sessionStorage, so a fresh tab stays quiet
   * and a reload does not replay the cue.  It only ever moves forward, so
   * switching filters cannot make already-seen rows look new again. */
  function markNewSince(options) {
    var nodes = document.querySelectorAll(options.selector);
    if (!nodes.length) return;

    var stored;
    try {
      stored = window.sessionStorage.getItem(options.key);
    } catch (error) {
      return; /* Private mode: no baseline, so no cue. */
    }

    var storedAt = stored ? Date.parse(stored) : NaN;
    var newest = null;
    var arrivals = [];

    Array.prototype.forEach.call(nodes, function (node) {
      var stamp = Date.parse(node.getAttribute(options.attr));
      if (isNaN(stamp)) return;
      if (newest === null || stamp > newest) newest = stamp;
      if (!isNaN(storedAt) && stamp > storedAt) arrivals.push(node);
    });

    if (!isNaN(storedAt)) {
      arrivals
        .sort(function (a, b) {
          return Date.parse(b.getAttribute(options.attr))
            - Date.parse(a.getAttribute(options.attr));
        })
        .slice(0, options.limit)
        .forEach(function (node) { node.classList.add(options.className); });
    }

    try {
      if (newest !== null && !(newest <= storedAt)) {
        window.sessionStorage.setItem(
          options.key, new Date(newest).toISOString()
        );
      }
    } catch (error) {
      /* Ignore: the cue is optional. */
    }
  }

  function initAlertArrivals() {
    markNewSince({
      key: ALERT_KEY,
      selector: '[data-alert-created]',
      attr: 'data-alert-created',
      limit: ALERT_LIMIT,
      className: 'dh-alert-new',
    });
  }

  function initAuditArrivals() {
    markNewSince({
      key: AUDIT_KEY,
      selector: '[data-log-created]',
      attr: 'data-log-created',
      limit: AUDIT_LIMIT,
      className: 'dh-log-new',
    });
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
    if (dataSaver && document.body) {
      document.body.classList.add('dh-save-data');
    }
    initCounts();
    flashSavedRow();
    initAlertArrivals();
    initAuditArrivals();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
