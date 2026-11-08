(() => {
  const apiBase = document.querySelector('meta[name="qa-api-base"]').content;
  const mounts = document.querySelector("#widget-mounts");
  const count = document.querySelector("#widget-count");
  let primary = null;
  let secondary = null;

  function updateCount() {
    count.textContent = `${Number(Boolean(primary)) + Number(Boolean(secondary))} active sessions`;
  }

  function attachPrimary() {
    if (primary) return;
    primary = window.QAWidget.mount({
      apiBase,
      title: "Fieldnotes service assistant",
      position: "bottom-right",
      openOnMount: true,
    });
    updateCount();
  }

  function attachSecondary() {
    if (secondary) return;
    secondary = window.QAWidget.mount({
      apiBase,
      title: "Fieldnotes independent session",
      position: "bottom-left",
      container: mounts,
      openOnMount: true,
    });
    updateCount();
  }

  document.querySelector("#destroy-primary").addEventListener("click", () => {
    primary?.destroy();
    primary = null;
    updateCount();
  });
  document.querySelector("#remount-primary").addEventListener("click", attachPrimary);
  document.querySelector("#mount-secondary").addEventListener("click", attachSecondary);
  document.querySelector("#destroy-secondary").addEventListener("click", () => {
    secondary?.destroy();
    secondary = null;
    updateCount();
  });

  attachPrimary();
})();
