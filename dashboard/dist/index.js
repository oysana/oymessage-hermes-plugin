// Dashboard tab: open the OyMessage page that ships with this plugin, in the same tab.
(function () {
  var page = '/dashboard-plugins/oymessage/app/index.html';
  var SDK = window.__HERMES_PLUGIN_SDK__;
  function OyMessageTab() {
    if (SDK && SDK.hooks) {
      SDK.hooks.useEffect(function () {
        window.location.replace(page);
      }, []);
    }
    return SDK && SDK.React
      ? SDK.React.createElement('a', { href: page }, 'Open OyMessage')
      : null;
  }
  window.__HERMES_PLUGINS__.register('oymessage', OyMessageTab);
})();
