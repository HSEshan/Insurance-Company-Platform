/** How long the object URL outlives the click; older Safari/Firefox read it asynchronously. */
export const REVOKE_DELAY_MS = 1000;

/**
 * Hand a Blob to the browser as a file download.
 *
 * The anchor is attached to the document for the click (detached anchors are
 * ignored by some browsers), and the object URL is revoked after a short delay
 * rather than immediately, which can cancel the download in older Safari and
 * Firefox.
 */
export function saveBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  try {
    downloadUrl(url, filename);
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(url), REVOKE_DELAY_MS);
  }
}

export function downloadUrl(url: string, filename = ""): void {
  const anchor = document.createElement("a");
  anchor.rel = "noopener";
  anchor.href = url;
  anchor.download = filename;
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  try {
    anchor.click();
  } finally {
    anchor.remove();
  }
}
