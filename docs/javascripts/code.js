// Material renders a navigation landmark for each code block's copy button.
// Name each set of controls after its section so adjacent examples are distinguishable.
document$.subscribe(() => {
  let heading = '';
  let number = 0;
  for (const node of document.querySelectorAll('article :is(h1, h2, h3, pre > nav.md-code__nav)')) {
    if (node.tagName !== 'NAV') {
      heading = node.textContent.trim();
      continue;
    }
    const sample = 'example ' + (++number) + (heading ? ' in ' + heading : '');
    node.setAttribute('aria-label', 'Code ' + sample);
    node.querySelector('[data-md-type="copy"]')?.setAttribute('aria-label', 'Copy to clipboard, ' + sample);
  }
});
