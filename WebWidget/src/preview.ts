/**
 * One reusable hover/focus preview surface for both the widget shadow root and
 * the admin document list. It is not a tooltip implementation detail of either
 * page: callers supply the anchor, the request, and the line renderer.
 *
 * The panel lives outside the scrolling content it points at and uses the top
 * layer when available, so a `.qa-panel { overflow: hidden }` or a scrollable
 * table never clips it.
 */

import { h } from "./render.js";

export interface PreviewLine {
  line: number;
  text: string;
  cited: boolean;
}

export interface PreviewWindow {
  start_line?: number;
  end_line?: number;
  cited_ranges?: Array<[number, number]>;
  lines?: PreviewLine[];
}

export interface PreviewData {
  status: "mapped" | "ambiguous" | "unavailable";
  basis?: string;
  message?: string;
  quoted?: string;
  windows?: PreviewWindow[];
}

export interface PreviewState {
  anchor: HTMLElement;
  data: PreviewData | null;
  loading: boolean;
  error: string | null;
}

export interface PreviewController {
  readonly element: HTMLElement;
  show(anchor: HTMLElement, request: () => Promise<PreviewData>): void;
  hide(anchor?: HTMLElement, options?: { immediate?: boolean }): void;
  destroy(): void;
}

const SHOW_DELAY_MS = 200;
const HIDE_DELAY_MS = 150;
const MAX_CACHE_ENTRIES = 32;
const MAX_CACHE_BYTES = 2 * 1024 * 1024;
const CACHE_TTL_MS = 30_000;

interface CacheValue {
  data: PreviewData;
  bytes: number;
  at: number;
}

export function createPreviewController(): PreviewController {
  const panel = h("div", {
    class: "qa-hover-preview", role: "dialog", "aria-label": "引用上下文预览",
    hidden: true,
  });
  const cache = new Map<string, CacheValue>();
  let current: PreviewState | null = null;
  let showTimer: ReturnType<typeof setTimeout> | null = null;
  let hideTimer: ReturnType<typeof setTimeout> | null = null;
  let requestSerial = 0;
  let cacheBytes = 0;
  let destroyed = false;
  let suppressedAnchor: HTMLElement | null = null;

  const clearTimers = (): void => {
    if (showTimer !== null) clearTimeout(showTimer);
    if (hideTimer !== null) clearTimeout(hideTimer);
    showTimer = null;
    hideTimer = null;
  };

  const remember = (key: string, data: PreviewData): void => {
    const bytes = new TextEncoder().encode(JSON.stringify(data)).byteLength;
    if (bytes > MAX_CACHE_BYTES) return;
    const previous = cache.get(key);
    if (previous) cacheBytes -= previous.bytes;
    cache.set(key, { data, bytes, at: Date.now() });
    cacheBytes += bytes;
    while (cache.size > MAX_CACHE_ENTRIES || cacheBytes > MAX_CACHE_BYTES) {
      const oldest = cache.keys().next().value;
      if (oldest === undefined) break;
      const value = cache.get(oldest);
      if (value) cacheBytes -= value.bytes;
      cache.delete(oldest);
      if (oldest === key) break;
    }
  };

  const recall = (key: string): PreviewData | null => {
    const value = cache.get(key);
    if (!value) return null;
    if (Date.now() - value.at > CACHE_TTL_MS) {
      cache.delete(key);
      cacheBytes -= value.bytes;
      return null;
    }
    return value.data;
  };

  const render = (): void => {
    panel.replaceChildren();
    if (!current) {
      panel.hidden = true;
      return;
    }
    const { data, loading, error, anchor } = current;
    panel.hidden = false;
    const closeButton = h(
      "button",
      {
        type: "button",
        class: "qa-hover-preview-close",
        "aria-label": "关闭预览",
      },
      "×",
    );
    closeButton.addEventListener("click", (event) => {
      event.stopPropagation();
      dismiss(true);
    });
    panel.append(h("div", { class: "qa-hover-preview-header" }, closeButton));
    if (loading) {
      panel.append(h("p", { class: "qa-hover-preview-status" }, "正在读取上下文…"));
    } else if (error) {
      panel.append(
        h("p", { class: "qa-hover-preview-status" }, error),
        h("p", { class: "qa-hover-preview-note" }, "点击文档链接可打开固定版本全文。"),
      );
    } else if (data) {
      if (data.status !== "mapped") {
        panel.append(
          h("p", { class: "qa-hover-preview-status" }, data.message ?? "无法精确定位上下文。"),
        );
        if (data.quoted) {
          panel.append(h("blockquote", { class: "qa-hover-preview-quote" }, data.quoted));
        }
      } else {
        let renderedLines = 0;
        for (const win of data.windows ?? []) {
          const lines = Array.isArray(win.lines) ? win.lines : [];
          if (lines.length === 0) continue;
          renderedLines += lines.length;
          const list = h("ol", { class: "qa-hover-preview-lines" });
          if (typeof win.start_line === "number") list.start = win.start_line;
          for (const line of lines) {
            list.append(
              h(
                "li",
                { class: line.cited ? "cited" : "", "data-line": String(line.line) },
                h("span", { class: "num" }, String(line.line)),
                h("span", { class: "text" }, line.text || " "),
              ),
            );
          }
          panel.append(list);
        }
        if (renderedLines === 0) {
          panel.append(h("p", { class: "qa-hover-preview-status" }, "没有可显示的上下文。"));
        }
      }
      panel.append(
        h(
          "p",
          { class: "qa-hover-preview-note" },
          "点击文档链接打开固定版本全文并定位。",
        ),
      );
    }
    place(panel, anchor);
  };

  const place = (element: HTMLElement, anchor: HTMLElement): void => {
    const rect = anchor.getBoundingClientRect();
    const viewportWidth = window.innerWidth || document.documentElement.clientWidth;
    const viewportHeight = window.innerHeight || document.documentElement.clientHeight;
    element.style.maxWidth = `${Math.max(240, Math.min(460, viewportWidth - 24))}px`;
    const box = element.getBoundingClientRect();
    let top = rect.bottom + 8;
    if (top + box.height > viewportHeight - 12) {
      top = rect.top - box.height - 8;
    }
    top = Math.max(12, Math.min(top, Math.max(12, viewportHeight - box.height - 12)));
    const left = Math.max(12, Math.min(rect.left, Math.max(12, viewportWidth - box.width - 12)));
    element.style.top = `${Math.round(top)}px`;
    element.style.left = `${Math.round(left)}px`;
  };

  const hideNow = (): void => {
    clearTimers();
    requestSerial += 1;
    current = null;
    render();
  };

  const dismiss = (restoreFocus: boolean): void => {
    const anchor = current?.anchor ?? null;
    hideNow();
    if (restoreFocus && anchor && anchor.isConnected) {
      suppressedAnchor = anchor;
      try {
        anchor.focus?.();
      } finally {
        if (suppressedAnchor === anchor) suppressedAnchor = null;
      }
    }
  };

  const start = (anchor: HTMLElement, request: () => Promise<PreviewData>): void => {
    if (destroyed) return;
    const key = anchor.dataset.previewKey ?? "";
    const serial = ++requestSerial;
    const cached = key ? recall(key) : null;
    current = { anchor, data: cached, loading: !cached, error: null };
    render();
    if (cached) return;
    request()
      .then((data) => {
        if (destroyed || serial !== requestSerial || current?.anchor !== anchor) return;
        if (key) remember(key, data);
        current = { anchor, data, loading: false, error: null };
        render();
      })
      .catch((error: unknown) => {
        if (destroyed || serial !== requestSerial || current?.anchor !== anchor) return;
        current = {
          anchor,
          data: null,
          loading: false,
          error: error instanceof Error ? error.message : "无法读取上下文。",
        };
        render();
      });
  };

  const show = (anchor: HTMLElement, request: () => Promise<PreviewData>): void => {
    if (destroyed) return;
    if (suppressedAnchor === anchor) {
      suppressedAnchor = null;
      return;
    }
    if (hideTimer !== null) {
      clearTimeout(hideTimer);
      hideTimer = null;
    }
    if (current?.anchor === anchor) return;
    clearTimers();
    showTimer = setTimeout(() => {
      showTimer = null;
      start(anchor, request);
    }, SHOW_DELAY_MS);
  };

  const hide = (anchor?: HTMLElement, options?: { immediate?: boolean }): void => {
    if (anchor && current?.anchor !== anchor && showTimer === null) return;
    if (options?.immediate) {
      hideNow();
      return;
    }
    clearTimers();
    hideTimer = setTimeout(() => {
      hideTimer = null;
      requestSerial += 1;
      current = null;
      render();
    }, HIDE_DELAY_MS);
  };

  panel.addEventListener("mouseenter", () => {
    if (hideTimer !== null) {
      clearTimeout(hideTimer);
      hideTimer = null;
    }
  });
  panel.addEventListener("mouseleave", () => hide());
  panel.addEventListener("keydown", (event) => {
    if ((event as KeyboardEvent).key === "Escape") {
      event.stopPropagation();
      dismiss(true);
    }
  });
  const onDocumentKeydown = (event: KeyboardEvent): void => {
    if (event.key !== "Escape" || !current) return;
    const path = typeof event.composedPath === "function" ? event.composedPath() : [];
    const target = event.target as Node | null;
    const insidePanel = path.includes(panel) || (target !== null && panel.contains(target));
    dismiss(insidePanel);
  };
  const onDocumentOutside = (event: Event): void => {
    if (!current) return;
    const path = typeof event.composedPath === "function" ? event.composedPath() : [];
    const target = event.target as Node | null;
    if (
      path.includes(panel)
      || path.includes(current.anchor)
      || (target !== null && (panel.contains(target) || current.anchor.contains(target)))
    ) {
      return;
    }
    hideNow();
  };
  const onScroll = (): void => {
    if (!current) return;
    if (!current.anchor.isConnected) {
      hideNow();
      return;
    }
    place(panel, current.anchor);
  };
  document.addEventListener("keydown", onDocumentKeydown);
  document.addEventListener("pointerdown", onDocumentOutside, true);
  document.addEventListener("click", onDocumentOutside, true);
  window.addEventListener("scroll", onScroll, true);
  window.addEventListener("resize", onScroll);

  return {
    element: panel,
    show,
    hide,
    destroy() {
      destroyed = true;
      suppressedAnchor = null;
      clearTimers();
      requestSerial += 1;
      document.removeEventListener("keydown", onDocumentKeydown);
      document.removeEventListener("pointerdown", onDocumentOutside, true);
      document.removeEventListener("click", onDocumentOutside, true);
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("resize", onScroll);
      panel.remove();
      cache.clear();
      cacheBytes = 0;
      current = null;
    },
  };
}
