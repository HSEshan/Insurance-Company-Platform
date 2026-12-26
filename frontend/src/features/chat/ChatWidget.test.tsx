import { screen, waitFor } from "@testing-library/react";
import { http } from "msw";
import { beforeEach, expect, it } from "vitest";
import { button, failure, field, ok, page } from "../../test/page";
import { API, server } from "../../test/server";
import { ChatWidget } from "./ChatWidget";

const session = (messages: object[] = []) => ({ id: "s", mode: "ai", messages });

beforeEach(() => {
  Element.prototype.scrollIntoView = () => {};
  server.use(
    http.get(`${API}/public/config`, () => ok({ chat_widget_enabled: true })),
    http.post(`${API}/chat/sessions`, () => ok(session())),
    http.post(`${API}/chat/sessions/s/messages`, () => failure("Down", 503)),
    http.get(`${API}/chat/sessions/s`, () => ok(session())),
  );
});

async function send(text: string) {
  const user = page(<ChatWidget context="landing" />);
  await user.click(await screen.findByRole("button", { name: "Open chat" }));
  await waitFor(() => expect(field("Message")).toBeEnabled());
  await user.type(field("Message"), text);
  await user.click(button("Send"));
  await screen.findByText("Down");
  return user;
}

it("puts the message back in the box when it could not be sent", async () => {
  await send("Is hail covered?");
  await waitFor(() => expect(field("Message")).toHaveValue("Is hail covered?"));
});

it("does not offer to resend a message the server did receive", async () => {
  server.use(http.get(`${API}/chat/sessions/s`, () =>
    ok(session([{ id: "1", role: "user", body: "Is hail covered?" }]))));
  await send("Is hail covered?");
  await waitFor(() => expect(button("Send")).not.toHaveTextContent("…"));
  expect(field("Message")).toHaveValue("");
});

it("moves focus into the chat and back to its button", async () => {
  const user = page(<ChatWidget context="landing" />);
  await user.click(await screen.findByRole("button", { name: "Open chat" }));
  await waitFor(() => expect(field("Message")).toHaveFocus());
  await user.click(button("Close chat"));
  expect(button("Open chat")).toHaveFocus();
});

it("restores a failed repeat even when an older message has the same text", async () => {
  const previous = session([{ id: "1", role: "user", body: "Hello" }]);
  server.use(
    http.post(`${API}/chat/sessions`, () => ok(previous)),
    http.get(`${API}/chat/sessions/s`, () => ok(previous)),
  );
  await send("Hello");
  await waitFor(() => expect(field("Message")).toHaveValue("Hello"));
});
