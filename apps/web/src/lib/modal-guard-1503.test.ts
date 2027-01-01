import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it } from "node:test";

const keys = ["document", "HTMLElement", "HTMLInputElement", "HTMLTextAreaElement"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

let dialogPresent = false;

class FakeElement {}
class FakeInput extends FakeElement {}
class FakeArea extends FakeElement {}

function fakeEvent(type: string, target: unknown): { type: string; target: unknown; prevented: boolean; preventDefault(): void } {
  return {
    type, target, prevented: false,
    preventDefault() { this.prevented = true; },
  };
}

beforeEach(() => {
  dialogPresent = false;
  Object.defineProperty(globalThis, "HTMLElement", { configurable: true, value: FakeElement });
  Object.defineProperty(globalThis, "HTMLInputElement", { configurable: true, value: FakeInput });
  Object.defineProperty(globalThis, "HTMLTextAreaElement", { configurable: true, value: FakeArea });
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    querySelector: (sel: string) =>
      sel === '[role="dialog"], [role="alertdialog"]' ? (dialogPresent ? {} : null) : null,
  } });
});

afterEach(() => {
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

describe("modal input guard (#1503)", () => {
  it("reports whether a modal dialog is open", async () => {
    const guard = await import("./modal-guard.ts");
    assert.equal(guard.modalDialogOpen(), false);
    dialogPresent = true;
    assert.equal(guard.modalDialogOpen(), true);
  });

  it("cancels background-bound text while a modal dialog is open", async () => {
    const guard = await import("./modal-guard.ts");
    dialogPresent = true;
    const onButton = fakeEvent("beforeinput", new FakeElement());
    guard.guardBackgroundInput(onButton as unknown as Event);
    assert.equal(onButton.prevented, true);
  });

  it("keeps text inside editable targets", async () => {
    const guard = await import("./modal-guard.ts");
    dialogPresent = true;
    const onInput = fakeEvent("beforeinput", new FakeInput());
    guard.guardBackgroundInput(onInput as unknown as Event);
    assert.equal(onInput.prevented, false);
    const onArea = fakeEvent("beforeinput", new FakeArea());
    guard.guardBackgroundInput(onArea as unknown as Event);
    assert.equal(onArea.prevented, false);
  });

  it("leaves input alone when no modal dialog is open", async () => {
    const guard = await import("./modal-guard.ts");
    const onButton = fakeEvent("beforeinput", new FakeElement());
    guard.guardBackgroundInput(onButton as unknown as Event);
    assert.equal(onButton.prevented, false);
    const other = fakeEvent("keydown", new FakeElement());
    dialogPresent = true;
    guard.guardBackgroundInput(other as unknown as Event);
    assert.equal(other.prevented, false);
  });
});
