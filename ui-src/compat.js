/* Torva compatibility layer for older Android System WebView (Chrome 74).
 * Modern browsers support flex gap natively and skip this polyfill. */
(function () {
  "use strict";

  function px(value) {
    var n = parseFloat(value);
    return isFinite(n) ? n : 0;
  }

  function flexGapSupported() {
    var host = document.documentElement || document.body;
    if (!host) return true;
    var box = document.createElement("div");
    box.style.cssText = "display:flex;flex-direction:column;row-gap:10px;position:absolute;left:-9999px;top:0;width:2px;visibility:hidden;";
    var a = document.createElement("div");
    var b = document.createElement("div");
    a.style.height = "10px";
    b.style.height = "10px";
    box.appendChild(a);
    box.appendChild(b);
    host.appendChild(box);
    var h = box.getBoundingClientRect().height;
    host.removeChild(box);
    return h >= 29;
  }

  if (flexGapSupported()) {
    window.__torvaFlexGapPolyfill = false;
    return;
  }
  window.__torvaFlexGapPolyfill = true;
  try { console.log("[compat] flex gap polyfill active"); } catch (_) {}

  var MARGINS = ["marginLeft", "marginRight", "marginTop", "marginBottom"];

  function saveOrig(child) {
    if (child.__fgOrig) return child.__fgOrig;
    var o = {};
    for (var i = 0; i < MARGINS.length; i++) o[MARGINS[i]] = child.style[MARGINS[i]] || "";
    child.__fgOrig = o;
    return o;
  }

  function restore(child) {
    var o = child.__fgOrig;
    if (!o) return;
    for (var i = 0; i < MARGINS.length; i++) child.style[MARGINS[i]] = o[MARGINS[i]];
  }

  function addMargin(child, prop, amount) {
    if (amount <= 0.01) return;
    var cs = window.getComputedStyle(child);
    var base = px(cs[prop]);
    child.style[prop] = (base + amount) + "px";
  }

  function processContainer(el) {
    if (!el || el.nodeType !== 1) return;
    var tag = el.tagName;
    if (tag === "SCRIPT" || tag === "STYLE" || tag === "LINK" || tag === "META") return;
    var cs = window.getComputedStyle(el);
    var display = cs.display;
    if (display !== "flex" && display !== "inline-flex") return;

    var rg = px(cs.rowGap || cs.getPropertyValue("row-gap"));
    var cg = px(cs.columnGap || cs.getPropertyValue("column-gap"));
    if (!rg && !cg) {
      var g = cs.gap || cs.getPropertyValue("gap");
      if (g && g.indexOf(" ") === -1 && g.indexOf("normal") === -1) rg = cg = px(g);
    }
    if (rg <= 0 && cg <= 0) return;

    var dir = cs.flexDirection || "row";
    var wrap = !!cs.flexWrap && cs.flexWrap !== "nowrap";
    var sig = dir + "|" + rg + "|" + cg + "|" + (wrap ? "w" : "n");
    if (el.__fgSig && el.__fgSig !== sig) {
      for (var j = 0; j < el.children.length; j++) {
        var oldChild = el.children[j];
        restore(oldChild);
        delete oldChild.__fgApplied;
      }
    }
    el.__fgSig = sig;

    var children = el.children;
    var isRow = dir === "row" || dir === "row-reverse";
    var rev = dir === "row-reverse" || dir === "column-reverse";
    for (var i = 0; i < children.length; i++) {
      var child = children[i];
      if (child.nodeType !== 1) continue;
      var ctag = child.tagName;
      if (ctag === "SCRIPT" || ctag === "STYLE" || ctag === "BR") continue;
      if (child.__fgApplied === sig) continue;
      if (child.__fgApplied) restore(child);
      else saveOrig(child);

      if (isRow) {
        if (wrap) {
          addMargin(child, "marginRight", cg);
          addMargin(child, "marginBottom", rg);
        } else if (i > 0) {
          addMargin(child, rev ? "marginRight" : "marginLeft", cg);
        }
      } else if (wrap) {
        addMargin(child, "marginBottom", rg);
        addMargin(child, "marginRight", cg);
      } else if (i > 0) {
        addMargin(child, rev ? "marginBottom" : "marginTop", rg);
      }
      child.__fgApplied = sig;
    }
  }

  function scan() {
    if (!document.body) return;
    var all = document.body.querySelectorAll("*");
    for (var i = 0; i < all.length; i++) processContainer(all[i]);
  }

  var scheduled = false;
  function schedule() {
    if (scheduled) return;
    scheduled = true;
    var run = function () {
      scheduled = false;
      scan();
    };
    if (window.requestAnimationFrame) window.requestAnimationFrame(run);
    else setTimeout(run, 16);
  }

  function start() {
    scan();
    if (window.MutationObserver) {
      var mo = new MutationObserver(function (mutations) {
        for (var i = 0; i < mutations.length; i++) {
          var m = mutations[i];
          if ((m.type === "attributes" && (m.attributeName === "class" || m.attributeName === "hidden")) ||
              (m.addedNodes && m.addedNodes.length)) {
            schedule();
            return;
          }
        }
      });
      mo.observe(document.body, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["class", "hidden"]
      });
    }
    window.addEventListener("resize", schedule);
    window.addEventListener("load", schedule);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
