import { onlineManager } from "@tanstack/react-query";
import { fireEvent, cleanup, screen, waitFor } from "@testing-library/react";
import { http } from "msw";
import { describe, expect, it, vi } from "vitest";
import { failure, field, ok, page } from "../../test/page";
import { API, server } from "../../test/server";

import { DocumentsCard } from "./DocumentsCard";

const docs = API + "/documents";
const storage = "https://storage.test/object";
const metadata = {
  owner_type: "claim", owner_id: "test", document_type: "repair_estimate",
  file_name: "estimate.txt", mime_type: "text/plain", file_size_bytes: 3,
};
const slot = { storage_bucket: "bucket", storage_key: "object" };

it("clicks and removes a download link after fetching the URL", async () => {
  server.use(
    http.get(docs, () => ok([{ ...metadata, id: "record", created_at: "2026-01-01" }])),
    http.get(docs + "/record/download", () => ok({ download_url: storage })),
  );
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  try {
    const user = page(<DocumentsCard ownerType="claim" ownerId="test" />, "customer");
    await user.click(await screen.findByRole("button", { name: "Download" }));
    await waitFor(() => expect(click).toHaveBeenCalledOnce());
    const link = click.mock.contexts[0];
    expect(link).toHaveAttribute("href", storage);
    expect(link).toHaveAttribute("rel", "noopener");
    expect(link).not.toBeInTheDocument();
  } finally {
    click.mockRestore();
  }
});

async function openCard() {
  const user = page(<DocumentsCard ownerType="claim" ownerId="test" />, "customer");
  await screen.findByText("No documents attached yet.");
  await user.selectOptions(field("Document type"), "repair_estimate");
  return user;
}

async function upload(failAt?: string) {
  const calls: string[] = [];
  const bodies: unknown[] = [];
  let saved = false;
  server.use(
    http.get(docs, () => ok(saved ? [{ ...metadata, id: "record", created_at: "2026-01-01" }] : [])),
    http.post(docs + "/presign-upload", async ({ request }) => {
      calls.push("presign");
      bodies.push(await request.json());
      return failAt === "presign" ? failure() : ok({ ...slot, upload_url: storage });
    }),
    http.put(storage, async ({ request }) => {
      calls.push("upload");
      bodies.push({
        data: await request.text(), auth: request.headers.get("authorization"),
        type: request.headers.get("content-type"),
      });
      return failAt === "upload" ? failure() : ok({});
    }),
    http.post(docs, async ({ request }) => {
      calls.push("record");
      bodies.push(await request.json());
      saved = failAt !== "record";
      return saved ? ok({ id: "record" }) : failure();
    }),
  );
  const user = await openCard();
  const file = new File(["abc"], metadata.file_name, { type: metadata.mime_type });
  // Some jsdom versions omit Blob.arrayBuffer, needed by Web Crypto.
  if (!file.arrayBuffer) file.arrayBuffer = async () => new TextEncoder().encode("abc").buffer;
  await user.upload(field("File"), file);
  return { calls, bodies };
}

describe("DocumentsCard", () => {
  it("uploads bytes without credentials, records the storage location and refreshes the list", async () => {
    const { calls, bodies } = await upload();
    await screen.findByRole("cell", { name: metadata.file_name });
    expect(calls).toEqual(["presign", "upload", "record"]);
    expect(bodies).toEqual([
      metadata,
      { data: "abc", auth: null, type: metadata.mime_type },
      { ...metadata, ...slot, checksum_sha256: crypto.subtle
        ? "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        : undefined },
    ]);
    expect(field("File")).toHaveValue("");
  });

  it("lets the same file be picked again after a failed upload", async () => {
    let attempts = 0;
    server.use(
      http.get(docs, () => ok([])),
      http.post(docs + "/presign-upload", () => { attempts += 1; return failure(); }),
    );
    const user = await openCard();
    const file = new File(["abc"], metadata.file_name, { type: metadata.mime_type });
    await user.upload(field("File"), file);
    await screen.findByText("Request refused");
    // Browsers fire no change event when the picked file is already selected.
    expect(field("File")).toHaveValue("");
    await user.upload(field("File"), file);
    await waitFor(() => expect(attempts).toBe(2));
  });

  it.each([
    ["presign", ["presign"]],
    ["upload", ["presign", "upload"]],
    ["record", ["presign", "upload", "record"]],
  ] as const)("stops on %s failure", async (step, expected) => {
    const { calls } = await upload(step);
    expect(await screen.findByText("Request refused")).toBeVisible();
    expect(calls).toEqual(expected);
    expect(field("File")).toBeEnabled();
    expect(screen.getByText("No documents attached yet.")).toBeVisible();
  });

  it.each([
    ["application/zip", 10, "Only images, PDFs, and text files can be uploaded."],
    ["text/plain", 25 * 1024 * 1024 + 1, "File exceeds the 25 MB upload limit."],
  ] as const)("rejects invalid %s uploads before presigning", async (type, size, message) => {
    let attempted = false;
    server.use(
      http.get(docs, () => ok([])),
      http.post(docs + "/presign-upload", () => { attempted = true; return failure(); }),
    );
    await openCard();
    const file = new File([], "test", { type });
    Object.defineProperty(file, "size", { value: size });
    fireEvent.change(field("File"), { target: { files: [file] } });
    expect(screen.getByText(message)).toBeVisible();
    expect(attempted).toBe(false);
  });
});


it("distinguishes a failed document list from zero attachments", async () => {
  server.use(http.get(docs, () => failure("Unavailable", 503)));
  page(<DocumentsCard ownerType="customer" ownerId="test" />, "customer");
  expect(await screen.findByText("Failed to load documents.")).toBeVisible();
  expect(screen.queryByText("No documents attached yet.")).toBeNull();
  expect(screen.queryByText("0 files")).toBeNull();
});

it("does not report an empty list while the first request is paused offline", () => {
  onlineManager.setOnline(false);
  try {
    page(<DocumentsCard ownerType="customer" ownerId="test" />, "customer");
    expect(screen.queryByText("No documents attached yet.")).toBeNull();
    expect(screen.getByText(/Loading/)).toBeVisible();
  } finally {
    cleanup();
    onlineManager.setOnline(true);
  }
});

it("keeps the loaded list on screen when a refresh fails", async () => {
  let loaded = false;
  server.use(
    http.get(docs, () => {
      if (loaded) return failure("Unavailable", 503);
      loaded = true;
      return ok([{ ...metadata, id: "record", created_at: "2026-01-01" }]);
    }),
    http.post(docs + "/presign-upload", () => ok({ ...slot, upload_url: storage })),
    http.put(storage, () => ok({})),
    http.post(docs, () => ok({ id: "second" })),
  );
  const user = page(<DocumentsCard ownerType="claim" ownerId="test" />, "customer");
  await screen.findByRole("cell", { name: metadata.file_name });
  await user.selectOptions(field("Document type"), "repair_estimate");
  const file = new File(["abc"], "second.txt", { type: metadata.mime_type });
  if (!file.arrayBuffer) file.arrayBuffer = async () => new TextEncoder().encode("abc").buffer;
  await user.upload(field("File"), file);
  expect(await screen.findByText(/may be out of date/)).toBeVisible();
  expect(screen.getByRole("cell", { name: metadata.file_name })).toBeVisible();
});

it("accepts an iPhone photo when the browser does not know its type", async () => {
  let sent: unknown;
  server.use(
    http.get(docs, () => ok([])),
    http.post(docs + "/presign-upload", async ({ request }) => {
      sent = await request.json();
      return failure("stop here");
    }),
  );
  const user = await openCard();
  await user.upload(field("File"), new File(["abc"], "IMG_0001.HEIC", { type: "" }));
  await screen.findByText("stop here");
  expect(sent).toMatchObject({ file_name: "IMG_0001.HEIC", mime_type: "image/heic" });
});
