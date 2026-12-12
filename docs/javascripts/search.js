// Material 9 listens for keyup. A paste, dictation or a touch keyboard can
// update the input without one. Notify only the search box, after composition.
const searchBox = document.querySelector('[data-md-component="search-query"]');
function refreshSearch(event) {
  if (!event.isComposing) event.target.dispatchEvent(new Event('keyup'));
}
searchBox?.addEventListener('input', refreshSearch);
searchBox?.addEventListener('compositionend', refreshSearch);
