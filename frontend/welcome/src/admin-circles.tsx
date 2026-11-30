import React, { useEffect, useRef, useState } from "react";
import { Button, Dialog } from "@santi020k/lumen-react";
import { allowed, date, mutationKey, partnersApi, TeamIdentity } from "./partners/api";
import { updateUrl, useUrlState } from "./url-state";
import {AdminSectionPanel} from "./admin-ui";
import {DataTable,Pager,PeriodToolbar,Provenance,SelectFilter,useFilter,useWorkspaceQuery} from "./circles-workspace-ui";
const CirclesPayments=React.lazy(()=>import("./circles-payments"));
import { Confirm, Empty, ErrorNotice, Loading, useMutation, useResource } from "./partners/shared";
import { CircleEmoji, CircleSpan, CirclesRichField, richForm } from "./circles-rich-field";
import "./admin-circles.css";
import "./circles-analytics.css";
import CirclesBulkUpload from "./circles-bulk-upload";
import {CircleCrop, CircleVideoCrop, circleUploadPath} from "./circles-video-crop";
const CirclesAnalytics = React.lazy(() => import("./circles-analytics"));
const CirclesReferrals = React.lazy(() => import("./circles-referrals"));

type RecordRow = Record<string, unknown> & { id: number | string };
type PageData = { items: RecordRow[]; page: number; has_more: boolean };
type PurchaseData = PageData & {
  paid: number|null; revenue_usd: string|null; revenue_stars?: number|null; revenue_rub?:string|null; review: number|null;
  summary_state?:string; collected_at?:string|null; stale?:boolean;
  popular: { kind: string; units: number; orders: number; revenue_usd: string }[];
};
type Guard = (go: () => void) => void;
const catalogueReads = { refresh: "manual" } as const;
const ledgerReads = { refresh: "focus" } as const;
type ItemType = "clips" | "authors" | "packs" | "tasks";
const tabs = [
  ["Аналитика", "analytics.view"], ["Рефералы", "analytics.view"], ["Пользователи", "analytics.view"], ["Платежи", "analytics.view"],
  ["Кружки", "content.view"], ["Тарифы", "pricing.manage"], ["Уведомления", "content.view"],
] as const;
const labels = {
  clips: ["Кружки", "кружок"], authors: ["Анкеты авторов", "анкету"],
  packs: ["Пакеты и цены", "пакет"], tasks: ["Задания", "задание"],
};
const statuses: Record<string, string> = {
  paid: "Оплачен", pending: "Счёт выставлен", queued: "В очереди", creating: "Готовится",
  review: "На сверке", invoice_unknown: "На сверке", expired: "Истёк", cancelled: "Отменён", refunded: "Возвращён",
  checkout: "Подтверждается",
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
        </details> : `${kindLabel(row.kind)} · ${row.units}`}</td><td>{typeof row.gateway_amount === "number" ? `${(row.gateway_amount/100).toFixed(2)} ${row.gateway_currency}` : typeof row.stars_amount === "number" ? `${row.stars_amount} Stars` : amount(row.price_cents)}</td>
        <td>{statuses[String(row.status)] || String(row.status)}
          {row.last_error_code ? <small>{String(row.last_error_code)}</small> : null}</td>
        <td>{displayDate(row.created_at)}</td>
      </tr>;
    })}</tbody>
  </table></div>;
}

function ViewGrant({ customer, isTest, changed, granted }: {
  customer: RecordRow; isTest: boolean; changed: (dirty: boolean) => void; granted: (balance: number) => void;
}) {
  const [packPage, setPackPage] = useState(1), [packId, setPackId] = useState("");
  const [units, setUnits] = useState(""), [reason, setReason] = useState("СБП — оплата подтверждена");
  const [error, setError] = useState(""), [result, setResult] = useState(""), [invalid, setInvalid] = useState("");
  const [confirm, setConfirm] = useState<{ body: Record<string, unknown>; units: number } | null>(null);
  const packs = useResource<PageData>(`/circles/packs?page=${packPage}`, true, false, catalogueReads);
  const mutation = useMutation(true), form = useRef<HTMLFormElement>(null);
  const available = packs.data?.items.filter(row => row.kind === "views" && row.published) ?? [];
  useEffect(() => { changed(Boolean(packId || units || reason !== "СБП — оплата подтверждена")); }, [packId, units, reason, changed]);
  useEffect(() => () => changed(false), [changed]);
  const submit = (event: React.FormEvent) => {
    event.preventDefault(); setError(""); setResult(""); setInvalid("");
    const pack = available.find(row => String(row.id) === packId);
    const quantity = packId ? Number(pack?.units) : Number(units);
    if (!Number.isSafeInteger(quantity) || quantity < 1 || quantity > 1000000) {
      setInvalid(packId ? "pack" : "units");
      setError("Выберите доступный пакет или укажите целое количество от 1 до 1 000 000.");
      form.current?.querySelector<HTMLElement>(packId ? "select" : "input")?.focus(); return;
    }
    if (reason.trim().length < 3) {
      setInvalid("reason");
      setError("Добавьте основание выдачи, не менее 3 символов.");
      form.current?.querySelector<HTMLElement>("[name=reason]")?.focus(); return;
    }
    setConfirm({ units: quantity, body: { is_test: isTest, reason: reason.trim(),
      ...(pack ? { pack_id: Number(pack.id), expected_units: quantity } : { units: quantity }) } });
  };
  return <section className="partners-panel" aria-label="Выдача просмотров">
    <h3>Выдать просмотры после оплаты по СБП</h3>
    <p>Начисление увеличит баланс. Бот отдельно уведомит пользователя; банковская оплата здесь не проверяется.</p>
    {customer.delivery_blocked ? <p role="status">Пользователь запретил доставку сообщений. Просмотры будут начислены без уведомления.</p> : null}
    <form ref={form} noValidate className="partners-form" onSubmit={submit} aria-busy={mutation.busy}>
      <label>Пакет просмотров <select value={packId} disabled={mutation.busy} aria-invalid={invalid === "pack"}
        aria-describedby={invalid === "pack" ? "grant-error" : undefined} onChange={event => { setPackId(event.target.value); setError(""); setInvalid(""); }}>
        <option value="">Количество вручную</option>
        {available.map(pack => <option key={pack.id} value={String(pack.id)}>{String(pack.units)} просмотров</option>)}
      </select></label>
      {packs.error && <ErrorNotice error={packs.error} retry={packs.reload} />}
      {packs.busy && !packs.data && <Loading />}
      <More page={packPage} hasMore={packs.data?.has_more} change={page => { setPackId(""); setPackPage(page); }} />
      {!packId && <label>Количество просмотров <input name="units" type="number" min={1} max={1000000} step={1}
        value={units} disabled={mutation.busy} aria-invalid={invalid === "units"} aria-describedby={invalid === "units" ? "grant-error" : undefined}
        onChange={event => { setUnits(event.target.value); setError(""); setInvalid(""); }} /></label>}
      <label>Основание выдачи <input name="reason" value={reason} maxLength={256} disabled={mutation.busy}
        aria-invalid={invalid === "reason"} aria-describedby={invalid === "reason" ? "grant-error" : undefined}
        onChange={event => { setReason(event.target.value); setError(""); setInvalid(""); }} /></label>
      {error && <p id="grant-error" role="alert">{error}</p>}
      {mutation.error && !confirm && <ErrorNotice error={mutation.error} />}
      {result && <p role="status">{result}</p>}
      <Button type="submit" disabled={mutation.busy}>Выдать просмотры</Button>
    </form>
    {confirm && <Confirm title="Подтвердить выдачу просмотров?" busy={mutation.busy} confirmLabel="Начислить просмотры"
      onCancel={() => setConfirm(null)} onConfirm={async () => {
        const response = await mutation.run<{ units: number; balance: number; notification_status: string }>(
          `/circles/customers/${customer.id}/grants`, confirm.body);
        if (!response) { if (confirm.body.pack_id) packs.reload(); return; }
        granted(response.balance); setConfirm(null); setPackId(""); setUnits(""); setReason("СБП — оплата подтверждена");
        setResult(`Начислено ${response.units} просмотров. Баланс: ${response.balance}. ` +
          (response.notification_status === "blocked" ? "Бот заблокирован пользователем; уведомление не отправлено." : "Уведомление поставлено в очередь."));
      }}>
      <p>{String(customer.name || customer.username || customer.telegram_id)} · Telegram ID {String(customer.telegram_id)}</p>
      <p>Начислить {confirm.units} просмотров. {String(confirm.body.reason)}</p>
      {mutation.error && <ErrorNotice error={mutation.error} />}
    </Confirm>}
  </section>;
}

function CustomerDetail({ customer, isTest, close, canGrant, changed }: {
  customer: RecordRow; isTest: boolean; close: () => void; canGrant: boolean; changed: (dirty: boolean) => void;
}) {
  const [history, setHistory] = useUrlState<string>("cw_user_history","views");
  const [balance,setBalance]=useState(Number(customer.views));
  const [page,setPage]=useUrlState<number>("cw_user_history_page",1);
  const path = `/circles/customers/${customer.id}`;
  const res = useResource<PageData>(history === "grants" ? `${path}/grants?is_test=${isTest}&page=${page}` :
    `${path}?is_test=${isTest}&history=${history}&page=${page}`, true, false, ledgerReads);
  const delivery: Record<string, string> = { pending: "Уведомление в очереди", processing: "Уведомление отправляется",
    sent: "Уведомление отправлено", blocked: "Бот заблокирован", dead: "Доставка не удалась", unknown: "Результат доставки неизвестен",
    cancelled: "Уведомление отменено" };
  return <section>
    <div className="partners-actions">
      <Button variant="outline" onClick={close}>К пользователям</Button>
      <label>История <select value={history} onChange={event => {
        setHistory(event.target.value); setPage(1);
      }}><option value="views">Просмотры</option><option value="purchases">Покупки</option><option value="grants">Начисления</option><option value="reactions">Реакции</option></select></label>
    </div>
    <h3>{String(customer.name || customer.username || customer.telegram_id)}</h3>
    <p>{customer.username ? `@${customer.username} · ` : ""}Telegram ID {String(customer.telegram_id)} · Баланс просмотров: {balance}</p>
    {canGrant && <ViewGrant customer={customer} isTest={isTest} changed={changed} granted={value => { setBalance(value); res.reload(); }} />}
    <Results resource={res}>{history === "purchases" ? <Orders items={res.data?.items ?? []} /> : history === "grants" ?
      <ul>{res.data?.items.map(row => <li key={row.id}>
        +{String(row.units)} просмотров · {String(row.actor)} · {displayDate(row.created_at)}<br />
        {String(row.reason)} · {delivery[String(row.notification_status)] ?? "Статус уведомления недоступен"}
      </li>)}</ul> :
      <ul>{res.data?.items.map(row => <li key={String(row.clip_id)}>
        {String(row.title)} · {row.reaction?Number(row.reaction)===1?"Лайк · ":"Дизлайк · ":""}{displayDate(row.accessed_at)}</li>)}</ul>}</Results>
    <More page={page} hasMore={res.data?.has_more} change={setPage} />
  </section>;
}

function Customers({ isTest, canGrant, guard, changed }: {
  isTest: boolean; canGrant: boolean; guard: Guard; changed: (dirty: boolean) => void;
}) {
  const query=useWorkspaceQuery();
  const [q,setQ]=useFilter("cw_user_q",""),[input,setInput]=useState(q);
  const [page,setPage]=useUrlState<number>("cw_page",1),[selected,select]=useUrlState<string>("cw_user","");
  useEffect(()=>setInput(q),[q]);
  const [scope,setScope]=useFilter("cw_scope","current"),[activity,setActivity]=useFilter("cw_activity"),[purchases,setPurchases]=useFilter("cw_user_purchases");
  const [trial,setTrial]=useFilter("cw_trial"),[delivery,setDelivery]=useFilter("cw_delivery"),[inviter,setInviter]=useFilter("cw_inviter","");
  const [sort,setSort]=useFilter("cw_user_sort","recent");
  const params=new URLSearchParams({q,scope,activity,purchases,trial,delivery,sort,page:String(page)});if(inviter)params.set("inviter",inviter);
  const res=useResource<PageData>(`/circles/customers?workspace=true&is_test=${isTest}&${query}&${params}`,true,false,{refresh:"manual"});
  const detail=useResource<RecordRow>(selected?`/circles/customers/${selected}/profile?is_test=${isTest}`:null,true,false,{refresh:"manual"});
  if(selected)return <div className="cw-page">{detail.error&&<><Button variant="outline" onClick={()=>guard(()=>select(""))}>К пользователям</Button><ErrorNotice error={detail.error} retry={detail.reload}/></>}
    {detail.busy&&!detail.data&&<Loading/>}{detail.data&&<CustomerDetail customer={detail.data} isTest={isTest} canGrant={canGrant} changed={changed}
      close={()=>guard(()=>{select("");res.reload();})}/>}</div>;
  return <div className="cw-page"><header className="cw-title"><div><h2>Пользователи</h2><p>Первые обращения в новый бот, активность и покупки. Баланс просмотров актуальный.</p></div></header>
    <PeriodToolbar reload={res.reload} busy={res.busy} sinceLabel={scope==="all"?"Вся база":"После переезда"}><SelectFilter label="История" value={scope} change={setScope} options={[["current","Новый бот"],["all","Вся база · архив"]]}/></PeriodToolbar>
    <AdminSectionPanel title="Найти пользователя"><div className="cw-filters"><form noValidate className="cw-filters" onSubmit={event=>{event.preventDefault();setQ(input.trim());}}>
      <label>ID, Telegram ID, имя или @username<input value={input} maxLength={64} onChange={e=>setInput(e.target.value)}/></label><Button type="submit" variant="outline">Найти</Button></form>
      <SelectFilter label="Активность" value={activity} change={setActivity} options={[["all","Все"],["active","Активные за 24 часа"],["inactive","Неактивные за 24 часа"]]}/>
      <SelectFilter label="Покупки" value={purchases} change={setPurchases} options={[["all","Все"],["yes","Есть оплаты"],["no","Нет оплат"]]}/>
      <SelectFilter label="Пробный доступ" value={trial} change={setTrial} options={[["all","Все"],["available","Есть остаток"],["used","Без остатка"]]}/>
      <SelectFilter label="Доставка" value={delivery} change={setDelivery} options={[["all","Все"],["available","Доступна"],["unavailable","Недоступна"]]}/>
      <label>ID пригласившего<input inputMode="numeric" value={inviter} onChange={e=>{if(/^\d*$/.test(e.target.value))setInviter(e.target.value);}}/></label>
      <SelectFilter label="Порядок" value={sort} change={setSort} options={[["recent","Сначала новые"],["oldest","Сначала старые"],["activity","Недавно активные"],["balance","По просмотрам"]]}/>
    </div><p className="cw-report-note">Период отбирает дату первого запуска нового бота. В архиве «Вся база» снимает ограничение по датам; остальные периоды исключают записи без известной даты запуска. Оплаты обновляются отдельно. Нулевой остаток пробного сам по себе не доказывает доставку видео.</p></AdminSectionPanel>
    <AdminSectionPanel title="Список пользователей"><Results resource={res}><DataTable label="Пользователи нового бота" head={["Пользователь","Первый запуск","Последнее действие","Просмотры / пробные","Оплаты","Пригласил / доставка"]}>
      {res.data?.items.map(row=><tr key={row.id}><th scope="row"><Button variant="ghost" onClick={()=>select(String(row.id))}>{String(row.name||row.username||row.telegram_id)}</Button>
        <small>№{String(row.id)} · {row.username?`@${row.username} · `:""}{String(row.telegram_id)}</small></th><td>{displayDate(row.started_at)}</td><td>{displayDate(row.last_activity_at)}</td>
        <td>{String(row.views)} / {String(row.trial_remaining??0)}</td><td>{String(row.paid_orders??"—")}</td><td>{row.inviter_id?`№${row.inviter_id}`:"Самостоятельно"}<small>{row.delivery_blocked?"Доставка недоступна":"Доставка доступна"}</small></td></tr>)}</DataTable></Results>
      <Pager page={page} more={res.data?.has_more} change={setPage}/></AdminSectionPanel><Provenance/>
  </div>;
}

type ClipMedia = {id: string; preview_url: string; duration_seconds: number; was_trimmed: boolean; size_bytes: number};

function VideoDropZone({ file, select }: { file: File | null; select: (file: File) => void }) {
  const [dragging, setDragging] = useState(false);
  return <label className="circles-dropzone" data-dragging={dragging} onDragOver={event => {
    event.preventDefault(); setDragging(true);
  }} onDragLeave={() => setDragging(false)} onDrop={event => {
    event.preventDefault(); setDragging(false);
    const dropped = event.dataTransfer.files[0];
    if (dropped) select(dropped);
  }}>
    <strong>{file?.name ?? "Перетащите видео сюда"}</strong>
    <span>или выберите файл до 40 МБ</span>
    <input aria-label="Выбрать видео" type="file" accept="video/*,.mp4,.mov,.webm,.mkv,.avi"
      onChange={event => { const chosen = event.target.files?.[0]; if (chosen) select(chosen); }} />
  </label>;
}

function ClipPreview({ url, duration, trimmed, size }: {
  url: string; duration: unknown; trimmed: unknown; size: unknown;
}) {
  return <figure className="circles-preview">
    <video aria-label="Предпросмотр кружка" controls playsInline preload="metadata" src={url} />
    <figcaption>
      {typeof duration === "number" && <span>{Math.round(duration * 10) / 10} с</span>}
      {typeof size === "number" && <span>{(size / 1024 / 1024).toFixed(1)} МБ</span>}
      {trimmed === true && <span>Видео обрезано</span>}
    </figcaption>
  </figure>;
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
  const [authorQuery, setAuthorQuery] = useState("");
  useEffect(() => {
    const timer = window.setTimeout(() => setAuthorQuery(authorSearch.trim()), 250);
    return () => window.clearTimeout(timer);
  }, [authorSearch]);
  const searchAuthors = kind === "clips" && !row && (!author || authorQuery);
  const authorOptions = useResource<PageData>(
    searchAuthors ? "/circles/authors?q=" + encodeURIComponent(authorQuery) : null, true, false, catalogueReads);
  const currentAuthorOptions = searchAuthors ? authorOptions.data?.items : undefined;
  const categories = useResource<{items: {id: string; name: string}[]}>(
    kind === "authors" ? "/circles/categories" : null, true, false, catalogueReads);
  const [category, setCategory] = useState(String(row?.gender ?? "female"));
  const [photo, setPhoto] = useState(String(row?.photo_id ?? ""));
  const [photoURL, setPhotoURL] = useState(String(row?.photo_url ?? ""));
  const [photoReset, resetPhoto] = useState(0);
  const [media, setMedia] = useState(String(row?.media_id ?? ""));
  const [prepared, setPrepared] = useState<ClipMedia>();
  const [crop,setCrop]=useState<CircleCrop>();
  const [archive, setArchive] = useState(false);
  const formRef = useRef<HTMLFormElement>(null);
  const [localError, setLocalError] = useState("");
  const [preview, setPreview] = useState(String(row?.preview_url ?? ""));
  const [localPreview, setLocalPreview] = useState("");
  useEffect(() => {
    if (!file) { setLocalPreview(""); return; }
    const url = URL.createObjectURL(file);
    setLocalPreview(url);
    return () => URL.revokeObjectURL(url);
  }, [file]);
  const emojis = useResource<CircleEmoji[]>(kind === "packs" ? null : "/circles/emoji", true, false, catalogueReads);
  const textField = (name: string, label: string, limit: number, rows?: number) =>
    <CirclesRichField name={name} label={label} initial={String(row?.[name] ?? "")} rows={rows} limit={limit}
      formatting={(row?.rich_text as Record<string, CircleSpan[]> | undefined)?.[name]}
      catalog={emojis.data ?? undefined} dirty={setDirty} />;
  const prices = canPrice && kind !== "tasks" && <>
    <label>Цена Crypto Pay, USD <input name="usd_price" inputMode="decimal"
      defaultValue={row?.price_cents ? (Number(row.price_cents) / 100).toFixed(2) : ""} /></label>
    <label>Цена, Stars <input name="stars_price" type="number" inputMode="numeric" min={1} max={1000000} step={1}
      defaultValue={String(row?.stars_price ?? "")} /></label>
    <label>Цена, ₽ <input name="rub_price" inputMode="decimal"
      defaultValue={row?.rub_price_cents ? (Number(row.rub_price_cents) / 100).toFixed(2) : ""} /></label>
  </>;
  const [busy, setBusy] = useState(false);
  const field = (name: string, title: string, type = "text", fallback = "", required = true) =>
    <label>{title}<input name={name} type={type} min={type === "number" ? "0" : undefined}
      defaultValue={String(row?.[name] ?? fallback)} required={required} /></label>;
  const choices = (name: string, title: string, options: [string, string][]) =>
    <label>{title}<select name={name} aria-label={title} defaultValue={String(row?.[name] ?? options[0][0])}>
      {options.map(([value, name]) => <option key={value} value={value}>{name}</option>)}
    </select></label>;
  const units: [string, string][] = [["views", "Просмотры"], ["reveals", "Раскрытия"]];
  const selectVideo = (selected: File) => {
    if (upload.busy) return;
    if (selected.size > 40 * 1024 * 1024) {
      setLocalError("Выберите файл размером до 40 МБ.");
      return;
    }
    setLocalError(""); setDirty(true); setFile(selected);
    setPrepared(undefined); setMedia(""); setPreview("");
    setCrop(undefined);
  };
  const prepareVideo = async () => {
    if (!file || upload.busy) return;
    setLocalError("");
    const data = new FormData();
    data.append("file", file);
    const saved = await upload.run<ClipMedia>(circleUploadPath(crop), data);
    if (saved) {
      setPrepared(saved); setMedia(saved.id); setPreview(saved.preview_url);
    }
  };
  const submit = async (form: FormData) => {
    if (busy || upload.busy) return;
    const value = (name: string) => String(form.get(name) ?? "");
    setBusy(true); setLocalError("");
    try {
      let body: Record<string, unknown>;
      const usd = value("usd_price").trim().replace(",", ".");
      const rub = value("rub_price").trim().replace(",", ".");
      const stars = value("stars_price");
      if ([usd, rub].some(price => price && !/^\d+(\.\d{1,2})?$/.test(price))) {
        setLocalError("Укажите сумму USD или ₽ с точностью до сотых."); return;
      }
      const pricing = canPrice ? {
        price_cents: usd ? Math.round(Number(usd) * 100) : null,
        rub_price_cents: rub ? Math.round(Number(rub) * 100) : null,
        stars_price: stars ? Number(stars) : null,
      } : {};
      if (kind === "clips") {
        if (!media) { setLocalError("Загрузите и проверьте видео перед сохранением."); return; }
        if (!selectedAuthor) { setLocalError("Выберите автора."); return; }
        body = { title: value("title"), author_id: Number(selectedAuthor), media_id: media,
          sort_order: Number(value("sort_order")), status: value("status"), rich_text: richForm(form, "title"), ...pricing };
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
          resale_allowed: published || Boolean(row?.resale_allowed), profile: value("profile"), published, rich_text: richForm(form, "name", "teaser", "profile"), ...pricing };
      } else if (kind === "packs") {
        body = { kind: row?.kind ?? value("kind"), units: row ? Number(row.units) : Number(value("units")),
          ...pricing, published: form.has("published") };
      } else {
        body = { title: value("title"), kind: value("kind"), target: Number(value("target")), rich_text: richForm(form, "title"),
          reward_kind: value("reward_kind"), reward: value("reward") ? Number(value("reward")) : null,
          published: form.has("published") };
      }
      if (await mutation.run(`/circles/${kind}${row ? `/${row.id}` : ""}`, body, row ? "PUT" : "POST")) done();
    } finally { setBusy(false); }
  };
  return <form noValidate ref={formRef} className="partners-form" onChange={() => setDirty(true)} onSubmit={event => {
    event.preventDefault();
    if (!event.currentTarget.reportValidity()) return;
    const form = new FormData(event.currentTarget);
    if (kind === "clips" && form.get("status") === "archived" && row?.status !== "archived") setArchive(true);
    else void submit(form);
  }}>
    {kind !== "clips" && <h3>{row ? `Редактировать ${labels[kind][1]}` : `Добавить ${labels[kind][1]}`}</h3>}
    <fieldset disabled={busy || upload.busy} className="partners-form">
      {kind === "authors" && <>
        {textField("name", "Имя автора", 128)}
        <label>Категория <select name="gender" aria-label="Категория" value={category} required
          disabled={categories.busy || !categories.data}
          onChange={event => { setCategory(event.target.value); setDirty(true); }}>
          {categories.data?.items.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select></label>
        {categories.error && <ErrorNotice error={categories.error} retry={categories.reload} />}
        {textField("teaser", "Описание анкеты", 256, 4)}
        {field("telegram_username", "Контакт автора в Telegram", "text", "", false)}
        <label>Фото автора <input type="file" accept="image/jpeg,image/png" key={photoReset} onChange={event =>
          setFile(event.target.files?.[0] ?? null)} /></label>
        {upload.error && <ErrorNotice error={upload.error} />}
        {(localPreview || photoURL) && <>
          <img src={localPreview || photoURL} alt="Предпросмотр фото автора" width={160} />
          <Button type="button" variant="outline" onClick={() => { setFile(null); setPhoto(""); setPhotoURL(""); resetPhoto(value => value + 1); setDirty(true); }}>
            Удалить фото
          </Button>
        </>}
        {textField("profile", "Полная анкета", 2000, 6)}
      </>}
      {kind === "clips" && <>
        {textField("title", "Название", 128)}
        {row ? <p>Автор <strong>{String(row.author_name ?? row.author_id)}</strong></p> : <>
          <label>Поиск автора по имени <input value={authorSearch} maxLength={64} onChange={event =>
            setAuthorSearch(event.target.value)} /></label>
          <label>Автор <select value={selectedAuthor} required onChange={event => {
            const id = event.target.value;
            setAuthor(id);
            setPickedAuthor(currentAuthorOptions?.find(item => String(item.id) === id));
          }}>
            <option value="">Выберите автора</option>
            {pickedAuthor && !currentAuthorOptions?.some(item => item.id === pickedAuthor.id) &&
              <option value={pickedAuthor.id}>{String(pickedAuthor.name)}</option>}
            {currentAuthorOptions?.map(item => <option key={item.id} value={item.id}>{String(item.name)}</option>)}
          </select></label>
          {authorOptions.error && <ErrorNotice error={authorOptions.error} retry={authorOptions.reload} />}
        </>}
        {field("sort_order", "Порядок в ленте", "number", "0")}
        {choices("status", "Состояние", Object.entries(statuses).filter(([key]) => ["draft", "published", "archived"].includes(key)))}
        {(!row || !row.published_at) && <>
          <VideoDropZone file={file} select={selectVideo} />
          {file&&<CircleVideoCrop file={file} value={crop} disabled={upload.busy} onChange={value=>{
            setCrop(value);setPrepared(undefined);setMedia("");setPreview("");setDirty(true);
          }}/>}
          <div className="circles-upload-actions">
            {!prepared && <Button type="button" variant="outline" disabled={!file || upload.busy}
              onClick={() => void prepareVideo()}>{upload.error ? "Повторить загрузку" : "Загрузить и обработать"}</Button>}
            <span role="status">{upload.busy ? "Загружаем и обрабатываем видео…" :
              prepared ? "Готово к проверке" : upload.error ? "Ошибка обработки" : ""}</span>
          </div>
          {upload.error && <ErrorNotice error={upload.error} />}
        </>}
        {preview && <ClipPreview url={preview} duration={prepared?.duration_seconds ?? row?.duration_seconds}
          size={prepared?.size_bytes ?? row?.size_bytes} trimmed={prepared?.was_trimmed ?? row?.was_trimmed} />}
      </>}
      {kind === "packs" && <>
        {row ? <p>{kindLabel(row.kind)} · {String(row.units)}</p> : <>
          <input type="hidden" name="kind" value="views" />{field("units", "Количество просмотров", "number")}
        </>}
      </>}
      {prices}
      {emojis.error && kind !== "packs" && <ErrorNotice error={emojis.error} retry={emojis.reload} />}
      {kind === "tasks" && <>
        {textField("title", "Название", 128)}
        {choices("kind", "Условие", [["clips", "Новые просмотры"], ["streak", "Дни подряд"], ["invite", "Приглашения"]])}
        {field("target", "Требуемое число", "number", "1")}
        {choices("reward_kind", "Награда", units)}
        {field("reward", "Размер награды", "number", "", false)}
      </>}
      {kind !== "clips" && <label>
        <input name="published" type="checkbox" defaultChecked={Boolean(row?.published)} /> Опубликовать
        {kind === "authors" && <small>Публикуйте только анкеты, для которых автор разрешил показ фото, продажу видео и раскрытие контакта.</small>}
      </label>}
      <div className="partners-actions"><Button type="submit" disabled={busy || upload.busy || (kind === "clips" && !media) || (kind === "authors" && !categories.data)}>{busy ? "Сохраняем…" : "Сохранить"}</Button>
        <Button type="button" variant="outline" disabled={busy} onClick={cancel}>Отмена</Button></div>
    </fieldset>
    {(localError || mutation.error) && <ErrorNotice error={localError || mutation.error} />}
    {archive && <Confirm title="Архивировать кружок?" busy={busy} confirmLabel="Архивировать"
      onCancel={() => setArchive(false)} onConfirm={async () => {
        if (formRef.current) await submit(new FormData(formRef.current));
        setArchive(false);
      }}><p>Кружок исчезнет из ленты. Покупатели сохранят доступ через историю.</p></Confirm>}
  </form>;
}

function Categories({writable, dirty}: {writable: boolean; dirty: (value: boolean) => void}) {
  const resource = useResource<{items: {id: string; name: string}[]}>("/circles/categories", true, false, catalogueReads);
  const mutation = useMutation(true);
  const [name, setName] = useState("");
  return <section aria-label="Категории анкет">
    <h3>Категории анкет</h3>
    {resource.error && <ErrorNotice error={resource.error} retry={resource.reload} />}
    {resource.busy && !resource.data && <Loading />}
    <ul>{resource.data?.items.map(item => <li key={item.id}>{item.name}</li>)}</ul>
    {writable && <form noValidate className="partners-form" onSubmit={async event => {
      event.preventDefault();
      if (await mutation.run("/circles/categories", {name: name.trim()})) {
        setName(""); dirty(false); resource.reload();
      }
    }}>
      <label>Название категории <input value={name} required maxLength={64}
        onChange={event => {setName(event.target.value); dirty(true);}} /></label>
      <Button type="submit" disabled={mutation.busy || !name.trim()}>
        {mutation.busy ? "Добавляем…" : "Добавить категорию"}
      </Button>
      {mutation.error && <ErrorNotice error={mutation.error} />}
    </form>}
  </section>;
}

function Catalogue({ kind, access, dirty, guard, author, openClips, retained = () => {} }: {
  retained?: (value: boolean) => void; kind: ItemType; access: TeamIdentity; author?: RecordRow; openClips: (row: RecordRow) => void; dirty: (value: boolean) => void; guard: Guard;
}) {
  const [page, setPage] = useState(1);
  const [edit, setEdit] = useState<RecordRow | "create" | null>(null);
  const [linkedClip] = useUrlState<string>("cw_clip", "");
  const linked = useResource<RecordRow>(kind === "clips" && /^\d+$/.test(linkedClip) ? `/circles/clips/${linkedClip}/record` : null, true, false, catalogueReads);
  useEffect(() => { if (linked.data) setEdit(linked.data); }, [linked.data]);
  const [query, setQuery] = useState("");
  const [committedQuery, setCommittedQuery] = useState("");
  const [status, setStatus] = useState("");
  const [processing, setProcessing] = useState("");
  const [sort, setSort] = useState("newest");
  const searchInput = useRef<HTMLInputElement>(null);
  const trigger = useRef<HTMLElement | null>(null);
  const clips = kind === "clips";
  const params = new URLSearchParams({page: String(page)});
  if (author) params.set("author_id", String(author.id));
  if (clips) {
    if (committedQuery) params.set("q", committedQuery);
    if (status) params.set("status", status);
    if (processing) params.set("processing", processing);
    params.set("sort", sort);
  }
  const res = useResource<PageData>(`/circles/${kind}?${params}`, true, false, catalogueReads);
  const writable = allowed(access, kind === "packs" ? "pricing.manage" : "content.edit");
  const finish = () => {
    setEdit(null); dirty(false);
    if (linkedClip) updateUrl({cw_clip:null},true);
    requestAnimationFrame(() => { if (trigger.current?.isConnected) trigger.current.focus({preventScroll: true}); });
  };
  const open = (row: RecordRow | "create") => {
    trigger.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    dirty(false); setEdit(row);
  };
  const editor = edit && <Editor key={edit === "create" ? "create" : edit.id} kind={kind}
    row={edit === "create" ? undefined : edit} setDirty={dirty} author={author} canPrice={allowed(access, "pricing.manage")}
    done={() => { finish(); res.reload(); }} cancel={() => guard(finish)} />;
  const selectedIndex = edit && edit !== "create" ? res.data?.items.findIndex(item => item.id === edit.id) ?? -1 : -1;
  const next = selectedIndex >= 0 ? res.data?.items[selectedIndex + 1] : undefined;
  return <section>
    {linked.error && <ErrorNotice error={linked.error} retry={linked.reload}/>}
    {clips && <div className="circles-filters">
      <form noValidate onSubmit={event => {event.preventDefault(); setCommittedQuery(query.trim()); setPage(1);}}>
        <label>Автор
          <span className="circles-search">
            <input ref={searchInput} type="search" value={query} maxLength={64}
              onChange={event => setQuery(event.target.value)} />
            {!!query && <Button type="button" variant="ghost" aria-label="Очистить поиск автора" onClick={() => {
              setQuery(""); setCommittedQuery(""); setPage(1); searchInput.current?.focus();
            }}>×</Button>}
          </span>
        </label>
        <Button type="submit" variant="outline">Найти</Button>
      </form>
      <label>Публикация <select value={status} aria-label="Публикация" onChange={event => {setStatus(event.target.value); setPage(1);}}>
        <option value="">Все статусы</option><option value="draft">Черновики</option>
        <option value="published">Опубликованные</option><option value="archived">Архив</option>
      </select></label>
      <label>Обработка <select value={processing} aria-label="Обработка" onChange={event => {setProcessing(event.target.value); setPage(1);}}>
        <option value="">Все видео</option><option value="processed">Готовы к проверке</option>
        <option value="legacy">Без данных обработки</option>
      </select></label>
      <label>По дате <select value={sort} aria-label="По дате" onChange={event => {setSort(event.target.value); setPage(1);}}>
        <option value="newest">Сначала новые</option><option value="oldest">Сначала старые</option>
      </select></label>
    </div>}
    {edit && (clips ? <Dialog open aria-label="Модерация кружка" className="partners-dialog circles-sheet"
      onOpenChange={visible => { if (!visible) guard(finish); }}>
      <header className="circles-sheet-header"><h3>{edit === "create" ? "Добавить кружок" : String(edit.title)}</h3>
        <Button variant="ghost" onClick={() => guard(finish)}>Закрыть</Button></header>
      {writable ? editor : edit !== "create" && <ClipPreview url={String(edit.preview_url)}
        duration={edit.duration_seconds} size={edit.size_bytes} trimmed={edit.was_trimmed} />}
      {next && <Button variant="outline" onClick={() => guard(() => setEdit(next))}>Следующий кружок</Button>}
    </Dialog> : editor)}
    {(!edit || clips) && writable && <Button onClick={() => guard(() => open("create"))}>Добавить {labels[kind][1]}</Button>}
    {clips && writable && !edit && <CirclesBulkUpload key={access.username} account={access.username} canPrice={allowed(access, "pricing.manage")}
      initialAuthor={author ? {id:Number(author.id),name:String(author.name),published:typeof author.published === "boolean" ? author.published : undefined} : undefined}
      dirty={dirty} retained={retained} done={res.reload} />}
    <Results resource={res}><div className="partners-table-scroll"><table className="partners-table">
      <thead><tr>{!clips && <th>ID</th>}<th>{labels[kind][0]}</th>
        {clips && <><th>Автор</th><th>Загружен</th><th>Длительность</th><th>Обработка</th></>}
        <th>Публикация</th>{(writable || clips) && <th>Действия</th>}</tr></thead>
      <tbody>{res.data?.items.map(row => <tr key={row.id}>
        {!clips && <td>{row.id}</td>}<td>{kind === "packs" ? `${kindLabel(row.kind)} · ${row.units} · ${amount(row.price_cents)}`
          : String(row.title ?? row.name)}
          {kind === "tasks" ? <small> · выполнено {String(row.completed ?? 0)}</small> : null}
          {clips && !!row.price_cents && <small> · {amount(row.price_cents)}</small>}
          {kind === "authors" && <Button variant="ghost" onClick={() => guard(() => openClips(row))}>Кружки автора</Button>}</td>
        {clips && <><td>{String(row.author_name ?? "—")}</td><td>{displayDate(row.created_at)}</td>
          <td>{typeof row.duration_seconds === "number" ? Math.round(row.duration_seconds) + " с" : "—"}</td>
          <td>{row.duration_seconds ? "Готов к проверке" : "Без данных"}</td></>}
        <td><span className="circles-status" data-status={String(row.status ?? "")}>
          {row.status ? statuses[String(row.status)] : row.published ? "Опубликовано" : "Черновик"}</span></td>
        {(writable || clips) && <td><Button variant="outline" onClick={() => guard(() => open(row))}>
          {clips ? "Проверить" : "Редактировать"}</Button></td>}
      </tr>)}</tbody>
    </table></div></Results>
    <More page={page} hasMore={res.data?.has_more} change={next => guard(() => { finish(); setPage(next); })} />
  </section>;
}

function Notices({writable, setDirty}: {writable: boolean; setDirty: (value: boolean) => void}) {
  const resource = useResource<{enabled: boolean; interval_hours: number; message: string; rich_text?: {message?: CircleSpan[]}}>("/circles/notifications", true, false, { ...catalogueReads, retainOnAuthError: true });
  const emojis = useResource<CircleEmoji[]>("/circles/emoji", true, false, catalogueReads);
  const mutation = useMutation(true);
  if (!resource.data) return resource.error ? <ErrorNotice error={resource.error} retry={resource.reload} /> : <Loading />;
  const policy = resource.data;
  return <form noValidate className="partners-form" onChange={() => setDirty(true)} onSubmit={async event => {
    event.preventDefault();
    if (!event.currentTarget.reportValidity()) return;
    const form = new FormData(event.currentTarget);
    if (await mutation.run("/circles/notifications", {
      enabled: form.has("enabled"), interval_hours: Number(form.get("interval")), message: String(form.get("message") ?? ""), rich_text: richForm(form, "message"),
    }, "PUT")) { setDirty(false); resource.reload(); }
  }}>
    {resource.error && <ErrorNotice error={resource.error} retry={resource.reload} />}
    <fieldset disabled={!writable || mutation.busy || resource.status === 403}>
      <label><input type="checkbox" name="enabled" defaultChecked={policy.enabled} /> Включить рассылку неактивным</label>
      <label>Расписание по Москве <select name="interval" defaultValue={policy.interval_hours}>
        <option value="4">Каждые 4 часа · 10:00, 14:00, 18:00, 22:00</option>
        <option value="3">Каждые 3 часа · 10:00, 13:00, 16:00, 19:00</option>
      </select></label>
      <CirclesRichField name="message" label="Текст уведомления" rows={5} initial={policy.message}
        formatting={policy.rich_text?.message} catalog={emojis.data ?? undefined} limit={500} dirty={setDirty} />
      {emojis.error && <ErrorNotice error={emojis.error} retry={emojis.reload} />}
      {writable && <Button type="submit">Сохранить</Button>}
    </fieldset>
    {mutation.error && <ErrorNotice error={mutation.error} />}
  </form>;
}

export default function AdminCircles({ access, onLeaveGuard }: {
  access: TeamIdentity; onLeaveGuard?: (guard: Guard | null) => void;
}) {
  const available = tabs.filter(([, permission]) => allowed(access, permission));
  const [selected, select] = useUrlState<string>("circles_tab", available[0]?.[0] ?? "Аналитика");
  const [catalogue, setKind] = useUrlState<"clips" | "authors" | "categories">("circles_catalogue", "clips");
  const kind = catalogue === "authors" || catalogue === "categories" ? catalogue : "clips";
  const [author, setAuthor] = useState<RecordRow>();
  const [realm, setRealm] = useUrlState("cw_realm",access.ledger_mode === "test"?"test":"live");
  const isTest=realm==="test";
  const setTest=(value:boolean)=>setRealm(value?"test":"live");
  const [dirty, setDirty] = useState(false);
  const [bulkRetained, setBulkRetained] = useState(false);
  const [leave, setLeave] = useState<(() => void) | null>(null);
  const guard: Guard = go => dirty ? setLeave(() => go) : go();
  useEffect(() => {
    onLeaveGuard?.(dirty ? guard : null);
    const unload = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    if (dirty) window.addEventListener("beforeunload", unload);
    return () => { onLeaveGuard?.(null); window.removeEventListener("beforeunload", unload); };
  }, [dirty, onLeaveGuard]);
  const tab = available.find(([name]) => name === (selected==="Покупки"?"Платежи":selected))?.[0] ?? available[0]?.[0];
  if (!tab) return <Empty>У вашей учётной записи нет доступа к разделам магазина.</Empty>;
  return <section className="partners-admin circles-admin" data-product="partners" aria-label="Кружочки">
    <nav className="partners-admin-nav" aria-label="Разделы магазина">{available.map(([name]) =>
      <Button key={name} variant="ghost" aria-current={tab === name ? "page" : undefined}
        onClick={() => guard(() => updateUrl({circles_tab:name,cw_page:null}))}>{name}</Button>)}</nav>
    {(tab === "Пользователи" || tab === "Платежи" || tab === "Аналитика" || tab === "Рефералы") && <label>Учёт
      <select value={String(isTest)} onChange={event => {
        const next = event.target.value === "true"; guard(() => setTest(next));
      }}>
        <option value="false">Реальный</option><option value="true">Тестовый</option>
      </select></label>}
    {tab === "Пользователи" && <Customers key={String(isTest)} isTest={isTest} canGrant={allowed(access, "access.manage")} guard={guard} changed={setDirty} />}
    {tab === "Платежи" && <React.Suspense fallback={<Loading/>}><CirclesPayments key={String(isTest)} isTest={isTest}/></React.Suspense>}
    {tab === "Аналитика" && <React.Suspense fallback={<Loading/>}><CirclesAnalytics key={String(isTest)} isTest={isTest}/></React.Suspense>}
    {tab === "Рефералы" && <React.Suspense fallback={<Loading/>}><CirclesReferrals key={String(isTest)} isTest={isTest}
      canManage={allowed(access,"payouts.manage")} guard={guard} setDirty={setDirty}/></React.Suspense>}
    {tab === "Кружки" && <>
      <nav className="partners-actions" aria-label="Управление каталогом">
        {(["clips", "authors"] as const).map(value =>
          <Button key={value} variant={kind === value ? "default" : "outline"}
            aria-pressed={kind === value} onClick={() => guard(() => {setAuthor(undefined); setKind(value);})}>{labels[value][0]}</Button>)}
        <Button variant={kind === "categories" ? "default" : "outline"}
          aria-pressed={kind === "categories"} onClick={() => guard(() => {setAuthor(undefined); setKind("categories");})}>
          Категории
        </Button>
      </nav>
      {author && <Button variant="outline" onClick={() => guard(() => setAuthor(undefined))}>Все кружки</Button>}
      {kind === "categories" ? <Categories writable={allowed(access, "content.edit")} dirty={setDirty} /> :
      <Catalogue key={kind + String(author?.id ?? "")} kind={kind} access={access} dirty={setDirty} guard={guard} retained={setBulkRetained}
        author={kind === "clips" ? author : undefined} openClips={row => {setAuthor(row); setKind("clips");}} />}
    </>}
    {tab === "Тарифы" && <Catalogue key="packs" kind="packs" access={access} dirty={setDirty} guard={guard}
      openClips={() => {}} />}
    {tab === "Уведомления" && <Notices writable={allowed(access, "content.edit")} setDirty={setDirty} />}
    {leave && <Confirm title={bulkRetained ? "Выйти из загрузки?" : "Выйти без сохранения?"} busy={false} onCancel={() => setLeave(null)}
      onConfirm={() => { setLeave(null); setDirty(false); leave(); }}>
      <p>{bulkRetained ? "Пакет и файлы сохранятся в этом браузере. Вернитесь в загрузку под той же учётной записью, чтобы продолжить." : "Несохранённые изменения будут потеряны."}</p>
    </Confirm>}
  </section>;
}
