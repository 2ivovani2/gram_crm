import {test, expect} from "@playwright/test";
import {readFileSync} from "node:fs";
import ts from "typescript";

const origin = process.env.WELCOME_CATALOG_TEST_URL;
test.skip(!origin, "Local Welcome server required");
const source = ts.transpileModule(readFileSync(new URL("../welcome/src/circles-bulk-storage.ts", import.meta.url), "utf8"),
  {compilerOptions: {target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS}}).outputText;

async function install(page) {
  await page.evaluate(source => {
    const exports = {};
    new Function("exports", source)(exports);
    window.bulkStorage = exports;
  }, source);
}
async function setup(page) {
  await page.route("**/*", route => route.fulfill({contentType: "text/html", body: "<!doctype html><title>Local storage test</title>"}));
  await page.goto(origin);
  await install(page);
}

test("bulk package restores real File bytes and metadata after reload, scoped to the account", async ({page}) => {
  await setup(page);
  await page.evaluate(async () => {
    const file = new File([new Uint8Array([0, 255, 128, 12])], "исходник.mov", {type: "video/quicktime", lastModified: 123456789});
    await window.bulkStorage.saveBulkDraft("first-admin", {common: {title: "Общее"}, rows: [{file, selected: true,
      title: "Название", spans: [{type: "bold", offset: 0, length: 8}], uploadKey: "stable-upload", saveKey: "stable-save",
      mediaId: "media-kept", attempt: {title: "Frozen save"}, status: "error"}]});
    await window.bulkStorage.saveBulkDraft("other-admin", {rows: [{file}], marker: "other-account"});
  });
  await page.reload();
  await install(page);
  const restored = await page.evaluate(async () => {
    const value = await window.bulkStorage.loadBulkDraft("first-admin");
    const row = value.rows[0];
    const original = IDBObjectStore.prototype.put;
    IDBObjectStore.prototype.put = function () { throw new Error("Restored File must reuse its existing blob"); };
    value.common.title = "После возвращения";
    const saving = window.bulkStorage.saveBulkDraft("first-admin", value);
    const synchronousAfterReload = JSON.parse(localStorage.getItem("gramly:circles:bulk:v1:first-admin")).data.common.title;
    await saving;
    IDBObjectStore.prototype.put = original;
    return {...value, synchronousAfterReload, rows: [{...row, file: {isFile: row.file instanceof File, name: row.file.name,
      type: row.file.type, lastModified: row.file.lastModified, bytes: Array.from(new Uint8Array(await row.file.arrayBuffer()))}}],
      unknownAccount: await window.bulkStorage.loadBulkDraft("unknown-admin")};
  });
  expect(restored.rows[0]).toMatchObject({selected: true, title: "Название", uploadKey: "stable-upload", saveKey: "stable-save",
    mediaId: "media-kept", attempt: {title: "Frozen save"}, status: "error",
    file: {isFile: true, name: "исходник.mov", type: "video/quicktime", lastModified: 123456789, bytes: [0, 255, 128, 12]}});
  expect(restored.rows[0].spans).toEqual([{type: "bold", offset: 0, length: 8}]);
  expect(restored.unknownAccount).toBeNull();
  expect(restored.synchronousAfterReload).toBe("После возвращения");
  await page.evaluate(() => window.bulkStorage.closeBulkDraft("first-admin"));
  expect(await page.evaluate(() => window.bulkStorage.loadBulkDraft("first-admin"))).toBeNull();
  expect(await page.evaluate(async () => {
    const value = await window.bulkStorage.loadBulkDraft("other-admin");
    return {marker: value.marker, name: value.rows[0].file.name, bytes: Array.from(new Uint8Array(await value.rows[0].file.arrayBuffer()))};
  })).toEqual({marker: "other-account", name: "исходник.mov", bytes: [0, 255, 128, 12]});
});

test("metadata journals synchronously without rewriting video blobs and failed writes never claim success", async ({page}) => {
  await setup(page);
  const result = await page.evaluate(async () => {
    const file = new File(["bytes"], "a.mp4", {type: "video/mp4", lastModified: 7});
    await window.bulkStorage.saveBulkDraft("admin", {title: "Before", file});
    const original = IDBObjectStore.prototype.put;
    let puts = 0;
    IDBObjectStore.prototype.put = function (...args) { puts++; return original.apply(this, args); };
    const saving = window.bulkStorage.saveBulkDraft("admin", {title: "After", file});
    const synchronous = JSON.parse(localStorage.getItem("gramly:circles:bulk:v1:admin")).data.title;
    await saving;
    IDBObjectStore.prototype.put = function () { throw new DOMException("fixture", "QuotaExceededError"); };
    let failed = "";
    try { await window.bulkStorage.saveBulkDraft("admin", {title: "Lost", file: new File(["new"], "b.mp4")}); }
    catch (error) { failed = error.message; }
    IDBObjectStore.prototype.put = function (...args) {
      const request = original.apply(this, args);
      request.addEventListener("success", () => this.transaction.abort());
      return request;
    };
    let aborted = "";
    try { await window.bulkStorage.saveBulkDraft("admin", {title: "Not committed", file: new File(["new"], "c.mp4")}); }
    catch (error) { aborted = error.message; }
    IDBObjectStore.prototype.put = original;
    const originalSet = Storage.prototype.setItem;
    Storage.prototype.setItem = function () { throw new DOMException("fixture", "QuotaExceededError"); };
    let journalFailure = "";
    try { await window.bulkStorage.saveBulkDraft("admin", {title: "Unsaved metadata", file}); }
    catch (error) { journalFailure = error.message; }
    Storage.prototype.setItem = originalSet;
    const preserved = await window.bulkStorage.loadBulkDraft("admin");
    return {synchronous, puts, failed, aborted, journalFailure, title: preserved.title, bytes: await preserved.file.text()};
  });
  expect(result).toMatchObject({synchronous: "After", puts: 0, title: "After", bytes: "bytes"});
  expect(result.failed).toContain("недостаточно места");
  expect(result.aborted).toContain("Не удалось сохранить");
  expect(result.journalFailure).toContain("недостаточно места");
});

test("missing files, wrong account envelopes and unavailable storage fail closed", async ({page}) => {
  await setup(page);
  const result = await page.evaluate(async () => {
    async function failure(run) { try { await run(); return ""; } catch (error) { return error.message; } }
    await window.bulkStorage.saveBulkDraft("admin", {file: new File(["bytes"], "a.mp4")});
    const journal = localStorage.getItem("gramly:circles:bulk:v1:admin");
    localStorage.setItem("gramly:circles:bulk:v1:other-admin", journal);
    const wrongAccount = await failure(() => window.bulkStorage.loadBulkDraft("other-admin"));
    await new Promise((resolve, reject) => {
      const request = indexedDB.deleteDatabase("gramly-circles-bulk-v1");
      request.onsuccess = resolve; request.onerror = () => reject(request.error);
    });
    const missing = await failure(() => window.bulkStorage.loadBulkDraft("admin"));
    localStorage.setItem("gramly:circles:bulk:v1:corrupt", JSON.stringify({version: 1, account: "corrupt", data: null}));
    const corrupt = await failure(() => window.bulkStorage.loadBulkDraft("corrupt"));
    const oversized=new File(["small fixture"],"too-big.mp4");
    Object.defineProperty(oversized,"size",{value:40*1024*1024+1});
    oversized.arrayBuffer=()=>{throw new Error("Oversized bytes must never be read");};
    const oversizedFile=await failure(()=>window.bulkStorage.saveBulkDraft("oversized",{file:oversized}));
    const emptyFile=await failure(()=>window.bulkStorage.saveBulkDraft("empty",{file:new File([],"empty.mp4")}));
    const emptyAccount = await failure(() => window.bulkStorage.saveBulkDraft("", {}));
    Object.defineProperty(window, "indexedDB", {value: undefined, configurable: true});
    const unsupported = await failure(() => window.bulkStorage.loadBulkDraft("admin"));
    return {wrongAccount, missing, corrupt, emptyAccount, unsupported,oversizedFile,emptyFile};
  });
  expect(result.wrongAccount).toContain("другой учётной записи");
  expect(result.missing).toContain("Не все файлы");
  expect(result.corrupt).toContain("повреждён");
  expect(result.oversizedFile).toContain("до 40 МБ");
  expect(result.emptyFile).toContain("непустые");
  expect(result.emptyAccount).toContain("учётную запись");
  expect(result.unsupported).toContain("хранилище браузера недоступно");
});
