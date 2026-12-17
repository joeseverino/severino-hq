"use strict";

// Each part on the Design page is drawn in a shadow root of its own, which
// the document's sheets never reach. One copy of them, built once, is adopted
// by every root: a page of a hundred parts parses HQ's sheets once, where a
// root that linked them would parse its own. A root links them only in its
// `<noscript>`, read where script is off.
//
// Loaded in the head, without `defer`: an animation frame's callback runs
// before that frame is drawn, so every root parsed by the first is drawn
// styled from it. A root parsed after a frame was drawn adopts the copy once
// the document is parsed.
(() => {
  let shared;
  const adopt = () => {
    shared ??= new CSSStyleSheet();
    if (!shared.cssRules.length) {
      const text = [...document.styleSheets]
        .filter((sheet) => sheet.ownerNode?.matches?.('link[rel="stylesheet"]'))
        .flatMap((sheet) => [...sheet.cssRules])
        .filter((rule) => !(rule instanceof CSSFontFaceRule || rule instanceof CSSImportRule))
        .map((rule) => rule.cssText)
        .join("\n");
      shared.replaceSync(text);
    }
    document.querySelectorAll(".specimen").forEach((host) => {
      if (host.shadowRoot && !host.shadowRoot.adoptedStyleSheets.length) host.shadowRoot.adoptedStyleSheets = [shared];
    });
  };
  requestAnimationFrame(adopt);
  document.addEventListener("DOMContentLoaded", adopt);
})();
