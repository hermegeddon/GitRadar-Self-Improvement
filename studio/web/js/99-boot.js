/* Boot: first route, first-run welcome tour (only when opened without a deep link). */
(function boot() {
  const deep = !!location.hash && location.hash !== '#' && location.hash !== '#/';
  if (!deep) history.replaceState(null, '', '#/home');
  NAV_STACK.push(location.hash);
  render();
  if (!deep && !S.tourDone) openTour(0);
})();
