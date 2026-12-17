'use strict';
// No host permissions, network requests, cookie access or content scripts.
let opening;
async function initialise() {
  if (opening) return opening;
  opening = (async () => {
    if (!await chrome.offscreen.hasDocument()) {
      await chrome.offscreen.createDocument({
        url: 'blank.html',
        reasons: ['DOM_PARSER'],
        justification: 'Prepare a local DOM parser document for windowless browser initialisation.'
      });
    }
  })().finally(() => { opening = null; });
  return opening;
}
chrome.runtime.onStartup.addListener(() => { initialise().catch(() => {}); });
chrome.runtime.onInstalled.addListener(() => { initialise().catch(() => {}); });
initialise().catch(() => {});
