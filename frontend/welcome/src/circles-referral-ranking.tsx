import React,{useEffect,useState} from "react";
import {Button} from "@santi020k/lumen-react";
import {AdminSectionPanel} from "./admin-ui";
import {date} from "./partners/api";
import {Empty,ErrorNotice,Loading,useResource} from "./partners/shared";
import {updateUrl,useUrlState} from "./url-state";
import {CoverageNotice,Coverage,DataTable,Money,num,Pager,percent,PeriodToolbar,Provenance,Rate,SelectFilter,useFilter,useWorkspaceQuery} from "./circles-workspace-ui";

type Referrer={id:number;name?:string;username?:string;starts:number;payers:number;orders:number;conversion:Rate;immature:number;earned_micro:number;rub_cents:number;usd_cents:number;stars:number};
type Meta={source_at:string|null;stale:boolean;since:string;until:string;coverage:Coverage};
type Ranking=Meta&{items:Referrer[];page:number;has_more:boolean;total:number};
type Detail=Meta&{user:{id:number;name:string;username:string|null};metrics:Referrer|null;wallet:Record<string,string>|null;page:number;has_more:boolean;
  items:({id:number;name?:string;username?:string;at:string;payer:boolean;orders:number;rub_cents:number;usd_cents:number;stars:number})[]};
export default function CirclesReferralRanking({isTest,history}:{isTest:boolean;history:(id:string)=>void}){
  const query=useWorkspaceQuery();
  const [sort,setSort]=useFilter("cw_ref_sort","starts"),[q,setQ]=useFilter("cw_ref_q","");
  const [input,setInput]=useState(q),[page,setPage]=useUrlState<number>("circles_referral_page",1),[selected,select]=useUrlState<string>("cw_referrer","");
  useEffect(()=>setInput(q),[q]);
  const list=useResource<Ranking>(`/circles/referrals?ranking=true&is_test=${isTest}&${query}&sort=${sort}&q=${encodeURIComponent(q)}&page=${page}`,true,false,{refresh:"manual"});
  const detail=useResource<Detail>(selected?`/circles/referrals/${selected}/report?is_test=${isTest}&${query}&page=${page}`:null,true,false,{refresh:"manual"});
  const meta=selected?detail.data:list.data;
  const known=Boolean(meta?.coverage.financial&&!meta.stale&&!(selected?detail.error:list.error));
  const resource=selected?detail:list;
  const go=(values:Record<string,string|number|null>)=>updateUrl({...values,circles_referral_page:null});
  return <div className="cw-page"><PeriodToolbar reload={resource.reload} busy={resource.busy}/>
    {resource.error&&<ErrorNotice error={resource.error} retry={resource.reload}/>}{resource.busy&&!resource.data&&<Loading/>}{meta&&<CoverageNotice data={{...meta,stale:meta.stale||Boolean(resource.error)}}/>}
    {selected?<><div className="cw-view-actions"><Button variant="outline" onClick={()=>go({cw_referrer:null})}>К рейтингу</Button>
      <Button variant="outline" onClick={()=>history(selected)}>Начисления и история</Button>
      <Button variant="outline" onClick={()=>go({circles_tab:"Пользователи",cw_inviter:selected})}>Приглашённые в реестре</Button>
      <Button variant="outline" onClick={()=>go({circles_tab:"Платежи",cw_inviter:selected,cw_page:null})}>Оплаты рефералов</Button></div>
      {detail.data&&<><AdminSectionPanel title={detail.data.user.name||detail.data.user.username||`Участник №${selected}`}
        description={`№${selected}${detail.data.user.username?` · @${detail.data.user.username}`:""}. История закрепления приглашений неизменна; ставки начислений сохраняются по операциям.`}>
        <dl className="cw-detail-list">{[["Старты за период",num(detail.data.metrics?.starts||0)],["Плательщики",known?num(detail.data.metrics?.payers||0):"—"],
          ["Оплата за 7 дней",percent(detail.data.metrics?.conversion,known)]].map(([label,value])=><div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
        <h3>Актуальный кошелёк · USDT</h3>{!detail.data.wallet?<p className="cw-report-note">Денежных начислений пока нет.</p>:<dl className="cw-detail-list">
          {[["Доступно","available"],["Ожидает","pending"],["В заявках","reserved"],["Выплачено","paid"],["Корректировки","debt"]].map(([label,key])=><div key={key}><dt>{label}</dt><dd>{detail.data?.wallet?.[key]??"—"} USDT</dd></div>)}</dl>}
      </AdminSectionPanel><AdminSectionPanel title="Приглашённые выбранной когорты" description="Уникальные новые пользователи выбранного периода. Их подтверждённые покупки учитываются до времени снимка, а не только до конца периода приглашения.">
        {!detail.data.items.length?<Empty>В выбранном периоде новых приглашённых нет. Финансовая история доступна отдельно.</Empty>:<DataTable label="Приглашённые" head={["Пользователь","Первый запуск по ссылке","Оплаты","Оплаченный номинал"]}>
          {detail.data.items.map(r=><tr key={r.id}><th scope="row"><Button variant="ghost" onClick={()=>go({circles_tab:"Пользователи",cw_user:r.id})}>{r.name||r.username||`№${r.id}`}</Button><small>№{r.id}</small></th>
            <td>{date(r.at)}</td><td>{known?num(r.orders):"—"}</td><td><Money values={r} known={known}/></td></tr>)}</DataTable>}
        <Pager page={page} more={detail.data.has_more} change={setPage}/>
      </AdminSectionPanel></>}
    </>:<AdminSectionPanel title="Кто приводит покупателей" description="Старт — первое закрепление нового пользователя. Повторные /start не считаются; участники без стартов в выбранном периоде скрыты.">
      <div className="cw-filters"><form noValidate className="cw-filters" onSubmit={e=>{e.preventDefault();setQ(input.trim());}}>
        <label>Участник, @username или ID<input value={input} maxLength={64} onChange={e=>setInput(e.target.value)}/></label><Button type="submit" variant="outline">Найти</Button></form>
        <SelectFilter label="Сортировать" value={sort} change={setSort} options={[["starts","По стартам"],["payers","По плательщикам"],["orders","По оплатам"],["earned","По заработку"]]}/></div>
      <p className="cw-report-note">Плательщики и суммы относятся к приглашённым выбранной когорты. Конверсия за семь дней — только для зрелых приглашений; заработок USDT — начисления выбранного периода, по исходным условиям.</p>
      {!list.data?.items.length&&!list.busy&&!list.error?<Empty>Нет пригласивших с новыми стартами в этом периоде.</Empty>:list.data&&<DataTable label="Рейтинг рефереров" head={["Пригласивший","Старты","Плательщики","Оплатили за 7 дней","Заказы","Суммы покупок","Заработок"]}>
        {list.data.items.map(r=><tr key={r.id}><th scope="row"><Button variant="ghost" onClick={()=>go({cw_referrer:r.id})}>{r.name||r.username||`№${r.id}`}</Button><small>№{r.id}{r.username?` · @${r.username}`:""}</small></th>
          <td><strong>{num(r.starts)}</strong></td><td>{known?num(r.payers):"—"}</td><td>{percent(r.conversion,known)}<small>{num(r.conversion.numerator)} / {num(r.conversion.denominator)} · ещё наблюдаем {num(r.immature)}</small></td>
          <td>{known?num(r.orders):"—"}</td><td><Money values={r} known={known}/></td><td>{known&&meta?.coverage.referrals!==false?(r.earned_micro/1000000).toLocaleString("ru-RU",{maximumFractionDigits:6}):"—"} USDT</td></tr>)}</DataTable>}
      <Pager page={page} more={list.data?.has_more} total={list.data?.total} change={setPage}/>
    </AdminSectionPanel>}<Provenance/>
  </div>;
}
