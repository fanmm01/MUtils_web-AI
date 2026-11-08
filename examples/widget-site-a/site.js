(() => {
  const apiBase = document.querySelector('meta[name="qa-api-base"]').content;
  const mounts = document.querySelector("#widget-mounts");
  const count = document.querySelector("#widget-count");
  let primary = null;
  let secondary = null;

  function renderCount() {
    const active = Number(Boolean(primary)) + Number(Boolean(secondary));
    count.textContent = `${active} widget instance${active === 1 ? "" : "s"}`;
  }

  function mountPrimary() {
    if (primary) return;
    primary = window.QAWidget.mount({
      apiBase,
      title: "Northstar product help",
      position: "bottom-right",
      openOnMount: true,
    });
    renderCount();
  }

  function mountSecondary() {
    if (secondary) return;
    secondary = window.QAWidget.mount({
      apiBase,
      title: "Northstar second session",
      position: "bottom-left",
      container: mounts,
      openOnMount: true,
    });
    renderCount();
  }

  document.querySelector("#destroy-primary").addEventListener("click", () => {
    primary?.destroy();
    primary = null;
    renderCount();
  });
  document.querySelector("#remount-primary").addEventListener("click", mountPrimary);
  document.querySelector("#mount-secondary").addEventListener("click", mountSecondary);
  document.querySelector("#destroy-secondary").addEventListener("click", () => {
    secondary?.destroy();
    secondary = null;
    renderCount();
  });

  mountPrimary();
})();
