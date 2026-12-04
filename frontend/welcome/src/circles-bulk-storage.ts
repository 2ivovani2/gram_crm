/** Browser-local package storage. The caller serializes checkpoints and owns the account's edit lock. */
const DATABASE = "gramly-circles-bulk-v1";
const FILES = "files";
const FILE_REF = "__gramly_bulk_file_v1";
const references = new Map<string, WeakMap<File, string>>();

type StoredFile = { account: string; id: string; bytes?: ArrayBuffer; blob?: Blob; name: string; type: string; lastModified: number };
type Journal = { version: 1; account: string; data: unknown };
class BulkStorageError extends Error {}

function storageError(error: unknown, action: string): Error {
  if (error instanceof BulkStorageError) return error;
  if (error instanceof DOMException && error.name === "QuotaExceededError")
    return new BulkStorageError("В браузере недостаточно места для пакета. Освободите место и повторите сохранение; не закрывайте эту страницу.");
  return new BulkStorageError(`Не удалось ${action} пакет в браузере. Проверьте доступ к локальному хранилищу и повторите действие.`);
}

function journalKey(account: string): string {
  if (typeof account !== "string" || !account.trim())
    throw new BulkStorageError("Не удалось определить учётную запись для сохранения пакета. Повторите вход.");
  if (typeof indexedDB === "undefined" || typeof localStorage === "undefined")
    throw new BulkStorageError("Локальное хранилище браузера недоступно. Откройте админку в браузере с поддержкой сохранения файлов.");
  return "gramly:circles:bulk:v1:" + account;
}

function accountReferences(account: string) {
  let known = references.get(account);
  if (!known) { known = new WeakMap(); references.set(account, known); }
  return known;
}

function database(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    let ended = false;
    const request = indexedDB.open(DATABASE, 1);
    request.onupgradeneeded = () => {
      const files = request.result.createObjectStore(FILES, { keyPath: ["account", "id"] });
      files.createIndex("account", "account");
    };
    request.onerror = () => { ended = true; reject(request.error); };
    request.onblocked = () => {
      ended = true;
      reject(new BulkStorageError("Закройте другие вкладки админки и повторите открытие пакета."));
    };
    request.onsuccess = () => {
      const db = request.result;
      db.onversionchange = () => db.close();
      if (ended) db.close();
      else { ended = true; resolve(db); }
    };
  });
}

async function inStore(mode: IDBTransactionMode, operation: (store: IDBObjectStore) => void): Promise<void> {
  const db = await database();
  return new Promise((resolve, reject) => {
    let failure: unknown;
    try {
      const transaction = db.transaction(FILES, mode);
      transaction.oncomplete = () => { db.close(); resolve(); };
      transaction.onabort = () => { db.close(); reject(failure ?? transaction.error); };
      transaction.onerror = () => { failure ??= transaction.error; };
      try { operation(transaction.objectStore(FILES)); }
      catch (error) { failure = error; transaction.abort(); }
    } catch (error) { db.close(); reject(error); }
  });
}

function encode(value: unknown, account: string, added: Map<File, string>): unknown {
  if (value instanceof File) {
    if (value.size<=0||value.size>40*1024*1024)
      throw new BulkStorageError("Сохраняйте непустые видео размером до 40 МБ. Уберите неподходящий файл и повторите действие.");
    let id = accountReferences(account).get(value) ?? added.get(value);
    if (!id) { id = crypto.randomUUID(); added.set(value, id); }
    return { [FILE_REF]: id };
  }
  if (Array.isArray(value)) return value.map(item => encode(item, account, added));
  if (value && typeof value === "object") {
    if (Object.getPrototypeOf(value) !== Object.prototype && Object.getPrototypeOf(value) !== null)
      throw new BulkStorageError("Не удалось сохранить данные пакета. Проверьте файлы и повторите действие.");
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, encode(item, account, added)]));
  }
  if (typeof value === "function" || typeof value === "symbol")
    throw new BulkStorageError("В пакете есть неподдерживаемые данные. Повторите сохранение после исправления.");
  if (typeof value === "number" && !Number.isFinite(value))
    throw new BulkStorageError("В данных пакета есть некорректное число. Исправьте его и повторите сохранение.");
  return value;
}

/** Existing files make this checkpoint synchronous, including before a browser reload. */
export async function saveBulkDraft<T>(account: string, value: T): Promise<void> {
  try {
    const key = journalKey(account);
    if (!value || typeof value !== "object" || Array.isArray(value))
      throw new BulkStorageError("Не удалось сохранить данные пакета. Повторите действие.");
    const added = new Map<File, string>();
    const journal: Journal = { version: 1, account, data: encode(value, account, added) };
    const metadata = JSON.stringify(journal);
    if (added.size) {
      // Binary buffers work in browsers that reject Blob/File structured-clone storage.
      // Read and commit one file at a time so a large package does not duplicate all video bytes in RAM.
      for (const [file, id] of added) {
        const bytes = await file.arrayBuffer();
        await inStore("readwrite", store => store.put({account, id, bytes,
          name:file.name,type:file.type,lastModified:file.lastModified} satisfies StoredFile));
        accountReferences(account).set(file,id);
      }
    }
    // Callers supply only draft metadata; files use refs, and authentication data/temporary URLs stay out.
    localStorage.setItem(key, metadata);
  } catch (error) { throw storageError(error, "сохранить"); }
}

export async function loadBulkDraft<T>(account: string): Promise<T | null> {
  try {
    const key = journalKey(account);
    const metadata = localStorage.getItem(key);
    if (metadata === null) return null;
    const journal = JSON.parse(metadata) as Journal;
    if (!journal || journal.version !== 1 || journal.account !== account || !journal.data
        || typeof journal.data !== "object" || Array.isArray(journal.data))
      throw new BulkStorageError("Сохранённый пакет повреждён или принадлежит другой учётной записи. Не начинайте повторную загрузку; обратитесь в поддержку.");
    const ids = new Set<string>();
    function collect(value: unknown) {
      if (!value || typeof value !== "object") return;
      if (FILE_REF in value) {
        const id = (value as Record<string, unknown>)[FILE_REF];
        if (typeof id !== "string" || !id) throw new BulkStorageError("Не удалось прочитать ссылки на файлы сохранённого пакета.");
        ids.add(id);
      } else for (const item of Object.values(value)) collect(item);
    }
    collect(journal.data);
    const files = new Map<string, File>();
    // Restore one binary record at a time; do not queue the whole video package in memory.
    for (const id of ids) await inStore("readonly", store => {
      const request = store.get([account, id]);
      request.onsuccess = () => {
        const record = request.result as StoredFile | undefined;
        if (record && record.account === account && record.id === id && (record.bytes instanceof ArrayBuffer || record.blob instanceof Blob)
            && typeof record.name === "string" && typeof record.type === "string" && Number.isFinite(record.lastModified))
          files.set(id, new File([record.bytes ?? record.blob!], record.name, {type:record.type,lastModified:record.lastModified}));
      };
    });
    if (files.size !== ids.size)
      throw new BulkStorageError("Не все файлы сохранённого пакета доступны в этом браузере. Пакет не изменён; не запускайте загрузку заново и обратитесь в поддержку.");
    for (const [id, file] of files) accountReferences(account).set(file, id);
    function decode(value: unknown): unknown {
      if (Array.isArray(value)) return value.map(decode);
      if (value && typeof value === "object") {
        if (FILE_REF in value) return files.get((value as Record<string, string>)[FILE_REF]);
        return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, decode(item)]));
      }
      return value;
    }
    return decode(journal.data) as T;
  } catch (error) { throw storageError(error, "восстановить"); }
}

/** Remove bytes only after the remaining journal is durably saved. */
export async function pruneBulkFiles(account:string):Promise<void>{
  const metadata=localStorage.getItem(journalKey(account));if(!metadata)return;
  const ids=new Set<string>();
  function collect(value:unknown){if(!value||typeof value!=="object")return;
    if(FILE_REF in value)ids.add(String((value as Record<string,unknown>)[FILE_REF]));
    else for(const child of Object.values(value))collect(child);
  }
  collect(JSON.parse(metadata));
  await inStore("readwrite",store=>{const cursor=store.index("account").openCursor(IDBKeyRange.only(account));
    cursor.onsuccess=()=>{const item=cursor.result;if(!item)return;if(!ids.has(item.value.id))item.delete();item.continue();};
  });
}

/** Only call after the user confirms closing a fully completed package. */
export async function closeBulkDraft(account: string): Promise<void> {
  let metadata: string | null = null, key = "";
  try {
    key = journalKey(account);
    metadata = localStorage.getItem(key);
    localStorage.removeItem(key);
    await inStore("readwrite", store => {
      const cursor = store.index("account").openKeyCursor(IDBKeyRange.only(account));
      cursor.onsuccess = () => {
        if (!cursor.result) return;
        store.delete(cursor.result.primaryKey);
        cursor.result.continue();
      };
    });
    references.delete(account);
  } catch (error) {
    if (key && metadata !== null) {
      try { localStorage.setItem(key, metadata); } catch { /* The caller must keep the current package open. */ }
    }
    throw storageError(error, "закрыть");
  }
}
