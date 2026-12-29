/**
 * Public widget entry. Each mount() call creates an independent instance with
 * its own shadow root, state and session. Permissions come from the credential
 * the host supplies, never from these options.
 */

import { createClient, type Client, type InferenceSelection, type RetrievalSelection } from "@qa/client";
import { WidgetController } from "./controller.js";
import { createPreviewController } from "./preview.js";
import type { PreviewController, PreviewData } from "./preview.js";
import { describeLocator, type StructuredLocator } from "./state.js";
import type { WidgetPosition } from "./view.js";

export interface WidgetOptions {
  /** Absolute base URL of the Q&A service, e.g. "https://qa.example.com". */
  apiBase?: string;
  /** Host-provided short-lived ticket getter; the widget never stores it. */
  getCredential?: () => string | null | Promise<string | null>;
  /** Default scope for the first session; omitted means auto selection. */
  initialSelection?: RetrievalSelection | null;
  /** Select a server inference profile for the first session. */
  initialInference?: InferenceSelection & { profile_id: string };
  title?: string;
  position?: WidgetPosition;
  /** Where the widget host element is appended; defaults to document.body. */
  container?: HTMLElement;
  openOnMount?: boolean;
  showKnowledgeSelector?: boolean;
  showInferenceSelector?: boolean;
  showRetrievalDiagnostics?: boolean;
  /** Pre-built SDK client (tests, or hosts sharing one client). */
  client?: Client;
}

export interface WidgetHandle {
  open(): void;
  close(): void;
  setSelection(selection: RetrievalSelection): Promise<void>;
  getSelection(): RetrievalSelection;
  destroy(): void;
}

export type { WidgetPosition };

/** Shared by the embedded widget and the admin document list. */
export { createPreviewController, describeLocator };
export type { PreviewController, PreviewData, StructuredLocator };

export function mount(options: WidgetOptions): WidgetHandle {
  const client = options.client ?? defaultClient(options);
  const controller = new WidgetController({
    client,
    title: options.title ?? "问答助手",
    position: options.position ?? "bottom-right",
    container: options.container ?? document.body,
    initialSelection: options.initialSelection ?? null,
    initialInference: options.initialInference ?? null,
    showKnowledgeSelector: options.showKnowledgeSelector ?? true,
    showInferenceSelector: options.showInferenceSelector ?? true,
    showRetrievalDiagnostics: options.showRetrievalDiagnostics ?? false,
  });
  if (options.openOnMount) controller.open({ focus: false });
  return {
    open: () => controller.open(),
    close: () => controller.close(),
    setSelection: (selection) => controller.setSelection(selection),
    getSelection: () => controller.getSelection(),
    destroy: () => controller.destroy(),
  };
}

function defaultClient(options: WidgetOptions): Client {
  if (!options.apiBase) throw new Error("QAWidget.mount: apiBase or client is required");
  return createClient({
    baseUrl: options.apiBase,
    ...(options.getCredential ? { getCredential: options.getCredential } : {}),
  });
}
