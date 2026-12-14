// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api, setManagementProfile } from "@/lib/api";
import ConfigPage from "./ConfigPage";

vi.mock("@/contexts/usePageHeader", () => ({ usePageHeader: () => ({ setEnd: vi.fn() }) }));
vi.mock("@/plugins", () => ({ PluginSlot: () => null }));

let root: Root;
let container: HTMLDivElement;
const writes: unknown[] = [];
let skin = "old";
let refuse = false;
let delay: Promise<void> | undefined;
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

beforeEach(async () => {
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  writes.length = 0;
  skin = "old";
  refuse = false;
  delay = undefined;
  setManagementProfile("worker");
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    const path = new URL(url, "http://offline.invalid").pathname;
    if ((path === "/api/config" || path === "/api/config/raw") && init.method === "PUT") {
      writes.push({ url, body: JSON.parse(String(init.body)) });
      await delay;
      return Response.json({ ok: !refuse }, { status: refuse ? 409 : 200 });
    }
    if (path === "/api/config") {
      return Response.json({ display: { personality: "friendly", skin }, toolsets: ["one", "two"] });
    }
    if (path === "/api/config/raw") return Response.json({ yaml: 'display:\n  skin: "${DEMO_THEME}"\n' });
    if (path === "/api/config/schema") {
      return Response.json({
        category_order: ["display"],
        fields: { "display.personality": { category: "display", type: "string" } },
      });
    }
    if (path === "/api/config/defaults") return Response.json({ display: { personality: "neutral" } });
    return Response.json({});
  });
  await act(async () => { root.render(<ConfigPage />); });
});

afterEach(async () => {
  await act(async () => { root.unmount(); });
  container.remove();
  setManagementProfile("");
  vi.unstubAllGlobals();
});

async function choose(value: string) {
  const input = container.querySelector<HTMLInputElement>("input:not([type='file'])")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function click(label: string) {
  const button = Array.from(container.querySelectorAll("button")).find(item => item.textContent === label)!;
  await act(async () => { button.click(); });
}

const save = () => click("Save");

const edit = (personality: string) => ({
  url: "/api/config?profile=worker",
  body: { config: { display: { personality } } },
});

it("keeps a newer skin and untouched toolsets out of an edit, including its later undo", async () => {
  await choose("concise");
  skin = "new";
  await api.getConfig();
  await save();
  await choose("friendly");
  await save();
  expect(writes).toEqual([edit("concise"), edit("friendly")]);
});

it("does not accept a refused edit as the baseline for the next save", async () => {
  await choose("another");
  refuse = true;
  await save();
  refuse = false;
  await save();
  expect(writes).toEqual([edit("another"), edit("another")]);
});

it("keeps the undo typed while a previous save was in flight", async () => {
  let finish!: () => void;
  delay = new Promise(resolve => { finish = resolve; });
  await choose("concise");
  await save();
  await choose("friendly");
  await act(async () => { finish(); });
  await save();
  expect(writes).toEqual([edit("concise"), edit("friendly")]);
});

it("resets the current category and skips an unchanged follow-up save", async () => {
  const reset = container.querySelector<HTMLButtonElement>('[aria-label^="Reset "]')!;
  await act(async () => { reset.click(); });
  const confirm = Array.from(document.querySelectorAll("button")).find(item => item.textContent === "Reset to defaults")!;
  await act(async () => { confirm.click(); });
  await save();
  await save();
  expect(writes).toEqual([edit("neutral")]);
});

it("honors a deliberate import, including arrays and values that matched the original form", async () => {
  const imported = { display: { personality: "friendly" }, toolsets: ["three"] };
  vi.stubGlobal("FileReader", class {
    result = JSON.stringify(imported);
    onload?: () => void;
    readAsText() { this.onload?.(); }
  });
  const input = container.querySelector<HTMLInputElement>("input[type=file]")!;
  Object.defineProperty(input, "files", { value: [new File([], "settings.json")] });
  await act(async () => { input.dispatchEvent(new Event("change", { bubbles: true })); });
  await save();
  expect(writes).toEqual([{ url: "/api/config?profile=worker", body: { config: imported } }]);
});

it("keeps the prior profile's pending save separate from the next profile's form", async () => {
  let finish!: () => void;
  delay = new Promise(resolve => { finish = resolve; });
  await choose("concise");
  setManagementProfile("other");
  await save();
  await act(async () => { root.render(<ConfigPage key="other" />); });
  await choose("concise");
  await act(async () => { finish(); });
  await save();
  expect(writes).toEqual([edit("concise"), { ...edit("concise"), url: "/api/config?profile=other" }]);
});

it("never falls through to a selected profile when the original form had no explicit owner", async () => {
  setManagementProfile("");
  await act(async () => { root.render(<ConfigPage key="own" />); });
  await choose("concise");
  setManagementProfile("other");
  await save();
  expect(writes).toEqual([]);
});

it("keeps explicit raw YAML intact and uses the refreshed form as its new baseline", async () => {
  await choose("unsaved");
  await click("YAML");
  skin = "new";
  await save();
  await click("Form");
  await save();
  expect(writes).toEqual([{
    url: "/api/config/raw?profile=worker",
    body: { yaml_text: 'display:\n  skin: "${DEMO_THEME}"\n' },
  }]);
});
