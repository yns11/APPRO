import { useEffect, useMemo, useState } from "react";
import { ArrowDownAZ, ChevronLeft, ChevronRight, ClipboardList, Download, Search } from "lucide-react";
import { useAdjustments, useFlags, useGrid, usePlanCells, usePerimeterLists } from "@/lib/queries";
import { usePerimeter } from "@/state/PerimeterContext";
import { usePageState } from "@/lib/pageState";
import { api } from "@/lib/api";
import { Card, Empty, ErrorBox, Segmented, SkeletonBlock } from "@/components/ui";
import { SimulationGrid } from "@/components/SimulationGrid";
import { SearchSelect } from "@/components/SearchSelect";
import { useLang } from "@/lib/i18n";

const PAGE_SIZES = [10, 20, 50, 100];

function useDebounced<T>(value: T, ms: number): T {
  const [v, setV] = useState(value);
  useEffect(() => { const t = setTimeout(() => setV(value), ms); return () => clearTimeout(t); }, [value, ms]);
  return v;
}

/**
 * Supply table: the simulation grid of the articles of the perimeter, one below the other, with
 * filters.  The perimeter is computed once on the server and served **page by page** (20 articles
 * by default) ; inside a page the grid only renders the cells in view.
 */
export default function SupplyTablePage() {
  const { perimeter, set, engineParams } = usePerimeter();
  const { lang, t } = useLang();
  // filters remembered between visits (per browser)
  const [filters, patch] = usePageState("tableau", { program: "", suppliers: [] as string[], search: "" });
  const { program, suppliers, search } = filters;
  const setProgram = (program: string) => patch({ program }); const setSuppliers = (suppliers: string[]) => patch({ suppliers }); const setSearch = (search: string) => patch({ search });
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(() => { try { return Number(localStorage.getItem("appro.grid.pageSize")) || 20; } catch { return 20; } });
  const [sort, setSort] = useState<"article" | "supplier">(() => { try { return localStorage.getItem("appro.grid.sort") === "supplier" ? "supplier" : "article"; } catch { return "article"; } });
  useEffect(() => { try { localStorage.setItem("appro.grid.sort", sort); } catch { /* private mode */ } }, [sort]);
  const q = useDebounced(search.trim(), 300);
  useEffect(() => { setPage(1); }, [program, suppliers, q, pageSize, perimeter.planner, sort]);
  useEffect(() => { try { localStorage.setItem("appro.grid.pageSize", String(pageSize)); } catch { /* private mode */ } }, [pageSize]);
  // the lists follow the planner chosen at the top of the page: his programmes and suppliers only
  const lists = usePerimeterLists(perimeter.planner);
  const programOptions = useMemo(() => (lists.data?.programs ?? []).map((p) => ({ id: p.id, label: p.name || p.id, hint: p.name ? p.id : undefined })), [lists.data]);
  const supplierOptions = useMemo(() => (lists.data?.suppliers ?? []).map((s) => ({ id: s.id, label: s.name || s.id, hint: s.id })), [lists.data]);
  useEffect(() => {   // a choice outside the new perimeter is dropped
    if (!lists.data) return;
    if (program && !lists.data.programs.some((p) => p.id === program)) setProgram("");
    if (suppliers.some((id) => !lists.data!.suppliers.some((s) => s.id === id))) setSuppliers(suppliers.filter((id) => lists.data!.suppliers.some((s) => s.id === id)));
  }, [lists.data, program, suppliers]);
  const grid = useGrid({ program_id: program || undefined, supplier_id: suppliers.length ? suppliers : undefined, q: q || undefined, page, page_size: pageSize, sort });
  const articles = useMemo(() => grid.data?.articles ?? [], [grid.data]);
  // the typed cells, adjustments and flags of the articles and of the window on screen (not every row ever typed)
  const scope = useMemo(() => ({ article_ids: articles.map((a) => a.article.article_id), date_from: grid.data?.period_start?.[0] }), [articles, grid.data]);
  const planCells = usePlanCells(scope, articles.length > 0);
  const adjustments = useAdjustments(scope, articles.length > 0);
  const flags = useFlags(scope, articles.length > 0);
  const total = grid.data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const exportUrl = api.downloadUrl("/api/exports/simulation.xlsx", { planner: engineParams.planner, granularity: perimeter.granularity === "week" ? "week" : "day", article_ids: articles.map((a) => a.article.article_id) });
  // printable inventory sheet of the filtered articles (every page, not only the current one)
  const inventoryUrl = api.downloadUrl("/api/exports/inventaire.pdf", { planner: engineParams.planner, program_id: program || undefined, supplier_id: suppliers.length ? suppliers : undefined, q: q || undefined, sort });

  return (
    <div className="page">
      <div className="page-header">
        <div className="title"><h1>{t("page.table")}</h1></div>
        <div className="actions">
          <Segmented size="sm" value={perimeter.granularity} onChange={(g) => set({ granularity: g })} options={[{ id: "default", label: t("page.default") }, { id: "day", label: t("page.day") }, { id: "week", label: t("page.week") }]} />
          <span className="lang-toggle" title={t("page.lang_title")}><Segmented size="sm" value={lang} onChange={(l) => set({ lang: l })} options={[{ id: "fr", label: "FR" }, { id: "en", label: "EN" }]} /></span>
          <a className="btn" href={inventoryUrl} target="_blank" rel="noopener" title={t("page.inventory_title")}><ClipboardList />{t("page.inventory")}</a>
          <a className="btn" href={exportUrl} title={t("page.excel_title")}><Download />{t("page.excel")}</a>
        </div>
      </div>
      <Card tight>
        <div className="row wrap">
          <div className="search" style={{ minWidth: 260 }}><Search /><input className="input sm" placeholder="Article ou désignation…" value={search} onChange={(e) => setSearch(e.target.value)} /></div>
          <SearchSelect value={program} onChange={setProgram} options={programOptions} placeholder="Tous les programmes" ariaLabel="Programme" loading={lists.isLoading} />
          <SearchSelect values={suppliers} onChangeMany={setSuppliers} options={supplierOptions} placeholder="Tous les fournisseurs (code ou nom)" ariaLabel="Fournisseurs" loading={lists.isLoading} />
          <button type="button" className={`btn sm ${sort === "supplier" ? "primary" : ""}`} onClick={() => setSort(sort === "supplier" ? "article" : "supplier")} title={sort === "supplier" ? "Trié par nom de fournisseur (cliquer pour revenir à l'ordre des articles)" : "Trier les articles par nom de leur fournisseur"}><ArrowDownAZ />Trier par nom de fournisseur</button>
          <div className="pager" style={{ marginLeft: "auto" }}>
            <span>{total === 0 ? "Aucun article" : `Articles ${(page - 1) * pageSize + 1}–${Math.min(page * pageSize, total)} sur ${total}`}</span>
            <button className="btn xs" disabled={page <= 1} onClick={() => setPage((p) => p - 1)} aria-label="Page précédente"><ChevronLeft /></button>
            <span>{page} / {pages}</span>
            <button className="btn xs" disabled={page >= pages} onClick={() => setPage((p) => p + 1)} aria-label="Page suivante"><ChevronRight /></button>
            <select className="select xs" value={pageSize} onChange={(e) => setPageSize(Number(e.target.value))} aria-label="Articles par page">
              {PAGE_SIZES.map((s) => <option key={s} value={s}>{s} / page</option>)}
            </select>
            {grid.isFetching && <span className="subtle">calcul…</span>}
          </div>
        </div>
      </Card>
      {grid.isError ? <ErrorBox error={grid.error} retry={() => grid.refetch()} /> : grid.isLoading || !grid.data ? <Card><SkeletonBlock rows={10} /></Card>
        : articles.length === 0 ? <Card><Empty title="Aucun article" hint="Modifier les filtres ou le périmètre (approvisionneur) en haut de page." /></Card> : (
          <Card flush tight>
            <SimulationGrid cols={grid.data} articles={articles} planCells={planCells.data ?? []} adjustments={adjustments.data ?? []} flags={flags.data ?? []} showArticleRows
              onSwitchDay={() => set({ granularity: "day" })} pending={grid.isPlaceholderData} />
          </Card>
        )}
    </div>
  );
}
