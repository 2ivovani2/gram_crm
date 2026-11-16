import React, { useEffect, useState } from "react";
import { Button } from "@santi020k/lumen-react";
import { allowed, date, TeamIdentity } from "./partners/api";
import { Confirm, Empty, ErrorNotice, Loading, useMutation, useResource } from "./partners/shared";
import "./admin-circles.css";

type RecordRow = Record<string, unknown> & { id: number | string };
type PageData = { items: RecordRow[]; page: number; has_more: boolean };
type PurchaseData = PageData & {
  paid: number; revenue_usd: string; review: number;
  popular: { kind: string; units: number; orders: number; revenue_usd: string }[];
};
type Guard = (go: () => void) => void;
type ItemType = "clips" | "authors" | "packs" | "tasks";
const tabs = [
  ["Пользователи", "analytics.view"], ["Покупки", "analytics.view"],
  ["Кружки", "content.view"], ["Уведомления", "content.view"],
] as const;
const labels = {
  clips: ["Кружки", "кружок"], authors: ["Анкеты авторов", "анкету"],
  packs: ["Пакеты и цены", "пакет"], tasks: ["Задания", "задание"],
};
const statuses: Record<string, string> = {
  paid: "Оплачен", pending: "Счёт выставлен", queued: "В очереди", creating: "Готовится",
  review: "На сверке", invoice_unknown: "На сверке", expired: "Истёк", cancelled: "Отменён",
  draft: "Черновик", published: "Опубликован", archived: "Архив",
};
const kindLabel = (value: unknown) => value === "views" ? "Просмотры" : "Раскрытия";
const displayDate = (value: unknown) => typeof value === "string" ? date(value) : "—";
const amount = (value: unknown) => typeof value === "number" ? `${(value / 100).toFixed(2)} USD` : "—";

function More({ page, hasMore, change }: { page: number; hasMore?: boolean; change: (page: number) => void }) {
  return <div className="partners-actions">
    {page > 1 && <Button variant="outline" onClick={() => change(page - 1)}>Назад</Button>}
    {hasMore && <Button variant="outline" onClick={() => change(page + 1)}>Далее</Button>}
  </div>;
}

function Results({ resource, children }: { resource: ReturnType<typeof useResource<PageData>>; children: React.ReactNode }) {
  if (resource.error) return <ErrorNotice error={resource.error} retry={resource.reload} />;
  if (resource.busy && !resource.data) return <Loading />;
  return resource.data?.items.length ? <>{children}</> : <Empty>По текущему запросу записей нет.</Empty>;
}

type PurchaseSnapshot = { title: string; clips: { id: number; title: string }[] };

function Orders({ items }: { items: RecordRow[] }) {
  return <div className="partners-table-scroll"><table className="partners-table">
    <thead><tr><th>Заказ</th><th>Что купили</th><th>Сумма</th><th>Состояние</th><th>Создан</th></tr></thead>
    <tbody>{items.map(row => {
      const purchase = row.purchase as PurchaseSnapshot | null | undefined;
      return <tr key={row.id}>
        <td>{row.id}</td><td>{purchase ? <details>
          <summary>{row.kind === "author" ? "Анкета" : "Кружок"} · {purchase.title}</summary>
          <ul>{purchase.clips.map(clip => <li key={clip.id}>{clip.title}</li>)}</ul>
        </details> : `${kindLabel(row.kind)} · ${row.units}`}</td><td>{amount(row.price_cents)}</td>
        <td>{statuses[String(row.status)] || String(row.status)}
          {row.last_error_code ? <small>{String(row.last_error_code)}</small> : null}</td>
        <td>{displayDate(row.created_at)}</td>
      </tr>;
    })}</tbody>
  </table></div>;
}

function CustomerDetail({ id, isTest, close }: { id: string; isTest: boolean; close: () => void }) {
  const [history, setHistory] = useState("views");
  const [page, setPage] = useState(1);
  const res = useResource<PageData>(`/circles/customers/${id}?is_test=${isTest}&history=${history}&page=${page}`, true);
  return <section>
    <div className="partners-actions">
      <Button variant="outline" onClick={close}>К пользователям</Button>
      <label>История <select value={history} onChange={event => {
        setHistory(event.target.value); setPage(1);
      }}><option value="views">Просмотры</option><option value="purchases">Покупки</option></select></label>
    </div>
    <Results resource={res}>{history === "purchases" ? <Orders items={res.data?.items ?? []} /> :
      <ul>{res.data?.items.map(row => <li key={String(row.clip_id)}>
        {String(row.title)} · {displayDate(row.accessed_at)}</li>)}</ul>}</Results>
    <More page={page} hasMore={res.data?.has_more} change={setPage} />
  </section>;
}

function Customers({ isTest }: { isTest: boolean }) {
  const [input, setInput] = useState("");
  const [query, setQuery] = useState("");
  const [selected, select] = useState("");
  const [page, setPage] = useState(1);
  const res = useResource<PageData>(`/circles/customers?is_test=${isTest}&page=${page}&q=${encodeURIComponent(query)}`, true);
  if (selected) return <CustomerDetail id={selected} isTest={isTest} close={() => select("")} />;
  return <section>
    <form className="partners-actions" onSubmit={event => {
      event.preventDefault(); setQuery(input.trim()); setPage(1);
    }}>
      <label>Имя, @username или Telegram ID <input value={input} maxLength={64} onChange={event => setInput(event.target.value)} /></label>
      <Button type="submit">Найти</Button>
    </form>
    <Results resource={res}><div className="partners-table-scroll"><table className="partners-table">
      <thead><tr><th>Пользователь</th><th>Бесплатные</th><th>Старые просмотры</th><th>Старые раскрытия</th><th>Последний визит</th></tr></thead>
      <tbody>{res.data?.items.map(row => <tr key={row.id}>
        <td><Button variant="ghost" onClick={() => select(String(row.id))}>
          {String(row.name || row.username || row.telegram_id)}</Button>
          {row.username ? <small> @{String(row.username)}</small> : null}</td>
        <td>{String(row.trial_remaining ?? 0)}</td><td>{String(row.views)}</td><td>{String(row.reveals)}</td><td>{displayDate(row.last_activity_at)}</td>
      </tr>)}</tbody>
    </table></div></Results>
    <More page={page} hasMore={res.data?.has_more} change={setPage} />
  </section>;
}

function Purchases({ isTest }: { isTest: boolean }) {
  const [page, setPage] = useState(1);
  const res = useResource<PurchaseData>(`/circles/purchases?is_test=${isTest}&page=${page}`, true);
  const data = res.data;
  return <section>
    {data && <>
      <dl className="partners-stats">
        <div><dt>Успешные оплаты</dt><dd>{data.paid}</dd></div>
        <div><dt>Выручка</dt><dd>{data.revenue_usd} USD</dd></div>
        <div><dt>На сверке</dt><dd>{data.review}</dd></div>
      </dl>
      {!!data.popular.length && <details><summary>Популярные пакеты</summary><ul>
        {data.popular.map(pack => <li key={`${pack.kind}-${pack.units}`}>
          {pack.kind === "author" ? "Анкеты" : pack.kind === "clip" ? "Кружки" : kindLabel(pack.kind)} · {pack.units} · {pack.orders} покупок</li>)}
      </ul></details>}
    </>}
    <Results resource={res}><Orders items={data?.items ?? []} /></Results>
    <More page={page} hasMore={data?.has_more} change={setPage} />
    <Legacy isTest={isTest} />
  </section>;
}

function Legacy({ isTest }: { isTest: boolean }) {
  const [kind, setKind] = useState("orders");
  const [page, setPage] = useState(1);
  const [open, setOpen] = useState(false);
  return <details onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Архив Gramly Partners</summary>
    <label>Записи <select value={kind} onChange={event => {
      setKind(event.target.value); setPage(1);
    }}><option value="orders">Счета</option><option value="payouts">Выплаты</option>
      <option value="grants">Купленные комплекты</option></select></label>
    {open && <LegacyRows isTest={isTest} kind={kind} page={page} change={setPage} />}
  </details>;
}

function LegacyRows({ isTest, kind, page, change }: { isTest: boolean; kind: string; page: number; change: (page: number) => void }) {
  const res = useResource<PageData>(`/circles/legacy?is_test=${isTest}&kind=${kind}&page=${page}`, true);
  return <><Results resource={res}><ul>{res.data?.items.map(row => <li key={row.id}>
    {row.id} · {statuses[String(row.status)] || String(row.status || (row.revoked_at ? "Отозван" : "Доступ выдан"))}
    {row.price_cents || row.amount_cents ? ` · ${amount(row.price_cents ?? row.amount_cents)}` : ""}
  </li>)}</ul></Results><More page={page} hasMore={res.data?.has_more} change={change} /></>;
}

function Editor({ kind, row, author, canPrice, done, cancel, setDirty }: {
  kind: ItemType; row?: RecordRow; author?: RecordRow; canPrice: boolean; done: () => void; cancel: () => void; setDirty: (dirty: boolean) => void;
}) {
  const mutation = useMutation(true);
  const upload = useMutation(true);
  const [file, setFile] = useState<File | null>(null);
  const [selectedAuthor, setAuthor] = useState(String(row?.author_id ?? author?.id ?? ""));
  const [pickedAuthor, setPickedAuthor] = useState(author);
  const [authorSearch, setAuthorSearch] = useState("");
  const authorOptions = useResource<PageData>("/circles/authors?q=" + encodeURIComponent(authorSearch), true);
  const [photo, setPhoto] = useState(String(row?.photo_id ?? ""));
  const [photoURL, setPhotoURL] = useState(String(row?.photo_url ?? ""));
  const [photoReset, resetPhoto] = useState(0);
  const [media, setMedia] = useState(String(row?.media_id ?? ""));
  const [reuse, setReuse] = useState(false);
  const [localError, setLocalError] = useState("");
  const [preview, setPreview] = useState(String(row?.preview_url ?? ""));
  const [localPreview, setLocalPreview] = useState("");
  useEffect(() => {
    if (!file) { setLocalPreview(""); return; }
    const url = URL.createObjectURL(file);
    setLocalPreview(url);
    return () => URL.revokeObjectURL(url);
  }, [file]);
  const [price, setPrice] = useState(row?.price_cents ? (Number(row.price_cents) / 100).toFixed(2) : "");
  const [busy, setBusy] = useState(false);
  const field = (name: string, title: string, type = "text", fallback = "", required = true) =>
    <label>{title}<input name={name} type={type} min={type === "number" ? "0" : undefined}
      defaultValue={String(row?.[name] ?? fallback)} required={required} /></label>;
  const choices = (name: string, title: string, options: [string, string][]) =>
    <label>{title}<select name={name} defaultValue={String(row?.[name] ?? options[0][0])}>
      {options.map(([value, name]) => <option key={value} value={value}>{name}</option>)}
    </select></label>;
  const units: [string, string][] = [["views", "Просмотры"], ["reveals", "Раскрытия"]];
  return <form className="partners-form" onChange={() => setDirty(true)} onSubmit={async event => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const value = (name: string) => String(form.get(name) ?? "");
    setBusy(true); setLocalError("");
    try {
      let body: Record<string, unknown>;
      const normalized = price.trim().replace(",", ".");
      if ((canPrice || kind === "packs") && normalized && !/^\d+(\.\d{1,2})?$/.test(normalized)) {
        setLocalError("Укажите цену в USD с точностью до цента."); return;
      }
      const pricing = canPrice ? {price_cents: normalized ? Math.round(Number(normalized) * 100) : null} : {};
      if (kind === "clips") {
        let mediaId = reuse ? value("media_id") : media;
        if (!mediaId && file) {
          const video = new FormData();
          video.append("file", file);
          const saved = await upload.run<{ id: string; preview_url: string }>("/media", video);
          if (!saved) return;
          mediaId = saved.id;
          setMedia(mediaId); setPreview(saved.preview_url);
        }
        if (!mediaId) { setLocalError("Выберите MP4 или укажите ID ранее загруженного файла."); return; }
        if (!selectedAuthor) { setLocalError("Выберите автора."); return; }
        body = { title: value("title"), author_id: Number(selectedAuthor), media_id: mediaId,
          sort_order: Number(value("sort_order")), status: value("status"), ...pricing };
      } else if (kind === "authors") {
        let photoId = photo;
        if (file) {
          if (file.size > 8 * 1024 * 1024) {
            setLocalError("Выберите фото JPEG или PNG размером до 8 МБ.");
            return;
          }
          const data = new FormData();
          data.append("file", file);
          const saved = await upload.run<{id: string; preview_url: string}>("/media?kind=photo", data);
          if (!saved) return;
          photoId = saved.id; setPhoto(photoId); setPhotoURL(saved.preview_url); setFile(null);
        }
        const published = form.has("published");
        body = { name: value("name"), gender: value("gender"), teaser: value("teaser"), photo_id: photoId || null,
          telegram_username: value("telegram_username").trim().replace(/^@/, "") || null,
          resale_allowed: published || Boolean(row?.resale_allowed), profile: value("profile"), published, ...pricing };
      } else if (kind === "packs") {
        body = { kind: value("kind"), units: Number(value("units")),
          price_cents: normalized ? Math.round(Number(normalized) * 100) : null, published: form.has("published") };
      } else {
        body = { title: value("title"), kind: value("kind"), target: Number(value("target")),
          reward_kind: value("reward_kind"), reward: value("reward") ? Number(value("reward")) : null,
          published: form.has("published") };
      }
      if (await mutation.run(`/circles/${kind}${row ? `/${row.id}` : ""}`, body, row ? "PUT" : "POST")) done();
    } finally { setBusy(false); }
  }}>
    <h3>{row ? `Редактировать ${labels[kind][1]}` : `Добавить ${labels[kind][1]}`}</h3>
    <fieldset disabled={busy} className="partners-form">
      {kind === "authors" && <>
        {field("name", "Имя автора")}
        {choices("gender", "Категория", [["female", "Женская"], ["male", "Мужская"]])}
        {field("teaser", "Публичное описание")}
        {field("telegram_username", "Контакт автора в Telegram", "text", "", false)}
        <label>Фото автора <input type="file" accept="image/jpeg,image/png" key={photoReset} onChange={event =>
          setFile(event.target.files?.[0] ?? null)} /></label>
        {(localPreview || photoURL) && <>
          <img src={localPreview || photoURL} alt="Предпросмотр фото автора" width={160} />
          <Button type="button" variant="outline" onClick={() => { setFile(null); setPhoto(""); setPhotoURL(""); resetPhoto(value => value + 1); setDirty(true); }}>
            Удалить фото
          </Button>
        </>}
        <label>Полная анкета <textarea name="profile" required maxLength={2000} rows={4}
          defaultValue={String(row?.profile || "")} /></label>
      </>}
      {kind === "clips" && <>
        {field("title", "Название")}
        {row ? <p>Автор <strong>{String(row.author_name ?? row.author_id)}</strong></p> : <>
          <label>Поиск автора по имени <input value={authorSearch} maxLength={64} onChange={event =>
            setAuthorSearch(event.target.value)} /></label>
          <label>Автор <select value={selectedAuthor} required onChange={event => {
            const id = event.target.value;
            setAuthor(id);
            setPickedAuthor(authorOptions.data?.items.find(item => String(item.id) === id));
          }}>
            <option value="">Выберите автора</option>
            {pickedAuthor && !authorOptions.data?.items.some(item => item.id === pickedAuthor.id) &&
              <option value={pickedAuthor.id}>{String(pickedAuthor.name)}</option>}
            {authorOptions.data?.items.map(item => <option key={item.id} value={item.id}>{String(item.name)}</option>)}
          </select></label>
          {authorOptions.error && <ErrorNotice error={authorOptions.error} retry={authorOptions.reload} />}
        </>}
        {field("sort_order", "Порядок в ленте", "number", "0")}
        {choices("status", "Состояние", Object.entries(statuses).filter(([key]) => ["draft", "published", "archived"].includes(key)))}
        {!row && <>
          <label><input type="checkbox" checked={reuse} onChange={event => setReuse(event.target.checked)} /> Использовать загруженное видео</label>
          {reuse ? field("media_id", "ID видео", "text", "", false) :
            <label>Видео MP4 <input type="file" accept="video/mp4,.mp4" onChange={event => {
              setFile(event.target.files?.[0] ?? null); setMedia(""); setPreview("");
            }} /></label>}
        </>}
        {(preview || localPreview) && <video controls preload="metadata" width={240} src={preview || localPreview} />}
      </>}
      {(kind === "authors" || kind === "clips") && canPrice &&
        <label>Цена, USD <input inputMode="decimal" placeholder="Без цены не продаётся"
          value={price} onChange={event => setPrice(event.target.value)} /></label>}
      {kind === "packs" && <>
        {choices("kind", "Тип", units)}{field("units", "Количество", "number")}
        <label>Цена, USD <input inputMode="decimal" value={price} onChange={event => setPrice(event.target.value)} /></label>
      </>}
      {kind === "tasks" && <>
        {field("title", "Название")}
        {choices("kind", "Условие", [["clips", "Новые просмотры"], ["streak", "Дни подряд"], ["invite", "Приглашения"]])}
        {field("target", "Требуемое число", "number", "1")}
        {choices("reward_kind", "Награда", units)}
        {field("reward", "Размер награды", "number", "", false)}
      </>}
      {kind !== "clips" && <label>
        <input name="published" type="checkbox" defaultChecked={Boolean(row?.published)} /> Опубликовать
        {kind === "authors" && <small>Публикуйте только анкеты, для которых автор разрешил показ фото, продажу видео и раскрытие контакта.</small>}
      </label>}
      <div className="partners-actions"><Button type="submit" disabled={busy}>{busy ? "Сохраняем…" : "Сохранить"}</Button>
        <Button type="button" variant="outline" disabled={busy} onClick={cancel}>Отмена</Button></div>
    </fieldset>
    {(localError || mutation.error || upload.error) && <ErrorNotice error={localError || mutation.error || upload.error} />}
  </form>;
}

function Catalogue({ kind, access, dirty, guard, author, openClips }: {
  kind: ItemType; access: TeamIdentity; author?: RecordRow; openClips: (row: RecordRow) => void; dirty: (value: boolean) => void; guard: Guard;
}) {
  const [page, setPage] = useState(1);
  const [edit, setEdit] = useState<RecordRow | "create" | null>(null);
  const res = useResource<PageData>("/circles/" + kind + "?page=" + page + (author ? "&author_id=" + author.id : ""), true);
  const writable = allowed(access, kind === "packs" ? "pricing.manage" : "content.edit");
  const finish = () => { setEdit(null); dirty(false); };
  return <section>
    {edit && <Editor key={edit === "create" ? "create" : edit.id} kind={kind}
      row={edit === "create" ? undefined : edit} setDirty={dirty} author={author} canPrice={allowed(access, "pricing.manage")}
      done={() => { finish(); res.reload(); }} cancel={() => guard(finish)} />}
    {!edit && writable && <Button onClick={() => setEdit("create")}>Добавить {labels[kind][1]}</Button>}
    <Results resource={res}><div className="partners-table-scroll"><table className="partners-table">
      <thead><tr><th>ID</th><th>{labels[kind][0]}</th><th>Состояние</th>{writable && <th>Действия</th>}</tr></thead>
      <tbody>{res.data?.items.map(row => <tr key={row.id}>
        <td>{row.id}</td><td>{kind === "packs" ? `${kindLabel(row.kind)} · ${row.units} · ${amount(row.price_cents)}`
          : String(row.title ?? row.name)}
          {kind === "tasks" ? <small> · выполнено {String(row.completed ?? 0)}</small> : null}
          {kind === "clips" ? <small> · {String(row.author_name ?? "")} · {amount(row.price_cents)}</small> : null}
          {kind === "authors" && <Button variant="ghost" onClick={() => guard(() => openClips(row))}>Кружки автора</Button>}</td>
        <td>{row.status ? statuses[String(row.status)] : row.published ? "Опубликовано" : "Черновик"}</td>
        {writable && <td><Button variant="outline" onClick={() => guard(() => { dirty(false); setEdit(row); })}>
          Редактировать</Button></td>}
      </tr>)}</tbody>
    </table></div></Results>
    <More page={page} hasMore={res.data?.has_more} change={next => guard(() => { finish(); setPage(next); })} />
  </section>;
}

function Notices({writable, setDirty}: {writable: boolean; setDirty: (value: boolean) => void}) {
  const resource = useResource<{enabled: boolean; interval_hours: number; message: string}>("/circles/notifications", true);
  const mutation = useMutation(true);
  if (resource.error) return <ErrorNotice error={resource.error} retry={resource.reload} />;
  if (!resource.data) return <Loading />;
  const policy = resource.data;
  return <form className="partners-form" onChange={() => setDirty(true)} onSubmit={async event => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    if (await mutation.run("/circles/notifications", {
      enabled: form.has("enabled"), interval_hours: Number(form.get("interval")), message: form.get("message"),
    }, "PUT")) { setDirty(false); resource.reload(); }
  }}>
    <fieldset disabled={!writable || mutation.busy}>
      <label><input type="checkbox" name="enabled" defaultChecked={policy.enabled} /> Включить рассылку неактивным</label>
      <label>Расписание по Москве <select name="interval" defaultValue={policy.interval_hours}>
        <option value="4">Каждые 4 часа · 10:00, 14:00, 18:00, 22:00</option>
        <option value="3">Каждые 3 часа · 10:00, 13:00, 16:00, 19:00</option>
      </select></label>
      <label>Текст уведомления <textarea name="message" defaultValue={policy.message} required maxLength={500} /></label>
      {writable && <Button type="submit">Сохранить</Button>}
    </fieldset>
    {mutation.error && <ErrorNotice error={mutation.error} />}
  </form>;
}

export default function AdminCircles({ access, onLeaveGuard }: {
  access: TeamIdentity; onLeaveGuard?: (guard: Guard | null) => void;
}) {
  const available = tabs.filter(([, permission]) => allowed(access, permission));
  const [selected, select] = useState<typeof tabs[number][0]>();
  const [kind, setKind] = useState<ItemType>("clips");
  const [author, setAuthor] = useState<RecordRow>();
  const [isTest, setTest] = useState(access.ledger_mode === "test");
  const [dirty, setDirty] = useState(false);
  const [leave, setLeave] = useState<(() => void) | null>(null);
  const guard: Guard = go => dirty ? setLeave(() => go) : go();
  useEffect(() => {
    onLeaveGuard?.(dirty ? guard : null);
    const unload = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    if (dirty) window.addEventListener("beforeunload", unload);
    return () => { onLeaveGuard?.(null); window.removeEventListener("beforeunload", unload); };
  }, [dirty, onLeaveGuard]);
  const tab = available.find(([name]) => name === selected)?.[0] ?? available[0]?.[0];
  if (!tab) return <Empty>У вашей учётной записи нет доступа к разделам магазина.</Empty>;
  return <section className="partners-admin circles-admin" data-product="partners" aria-label="Кружочки">
    <h2>Кружочки</h2>
    <nav className="partners-admin-nav" aria-label="Разделы магазина">{available.map(([name]) =>
      <Button key={name} variant="ghost" aria-current={tab === name ? "page" : undefined}
        onClick={() => guard(() => select(name))}>{name}</Button>)}</nav>
    {(tab === "Пользователи" || tab === "Покупки") && <label>Учёт
      <select value={String(isTest)} onChange={event => setTest(event.target.value === "true")}>
        <option value="false">Реальный</option><option value="true">Тестовый</option>
      </select></label>}
    {tab === "Пользователи" && <Customers key={String(isTest)} isTest={isTest} />}
    {tab === "Покупки" && <Purchases key={String(isTest)} isTest={isTest} />}
    {tab === "Кружки" && <>
      <nav className="partners-actions" aria-label="Управление каталогом">
        {(["clips", "authors"] as const).map(value =>
          <Button key={value} variant={kind === value ? "default" : "outline"}
            aria-pressed={kind === value} onClick={() => guard(() => {setAuthor(undefined); setKind(value);})}>{labels[value][0]}</Button>)}
      </nav>
      {author && <Button variant="outline" onClick={() => guard(() => setAuthor(undefined))}>Все кружки</Button>}
      <Catalogue key={kind + String(author?.id ?? "")} kind={kind} access={access} dirty={setDirty} guard={guard}
        author={author} openClips={row => {setAuthor(row); setKind("clips");}} />
    </>}
    {tab === "Уведомления" && <Notices writable={allowed(access, "content.edit")} setDirty={setDirty} />}
    {leave && <Confirm title="Выйти без сохранения?" busy={false} onCancel={() => setLeave(null)}
      onConfirm={() => { setLeave(null); setDirty(false); leave(); }}>
      <p>Несохранённые изменения будут потеряны.</p>
    </Confirm>}
  </section>;
}
