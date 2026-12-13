// Material adds the wrappers after parsing the article. A wide table must
// be reachable without a touch screen, even after zooming or rotating.
document$.subscribe(() => {
  const observer = new ResizeObserver(entries => {
    for (const { target } of entries) {
      const box = target.closest('.md-typeset__scrollwrap');
      if (box.scrollWidth > box.clientWidth + 1) {
        box.tabIndex = 0;
        box.setAttribute('role', 'region');
        box.setAttribute('aria-label', Array.from(box.querySelectorAll('th'), th => th.textContent).join(', '));
      } else {
        box.removeAttribute('tabindex');
        box.removeAttribute('role');
        box.removeAttribute('aria-label');
      }
    }
  });
  for (const box of document.querySelectorAll('article .md-typeset__scrollwrap')) {
    observer.observe(box);
    observer.observe(box.querySelector('table'));
  }
});
