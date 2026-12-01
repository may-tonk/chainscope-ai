/** 设置页中的本人长期记忆。列表与详情以 PG 为准，只有明确删除才二次确认。 */
import { useEffect, useRef, useState } from "react";
import { useAuth } from "../auth/session/AuthContext";
import { Link } from "react-router";
import { asApiError } from "../../shared/api/client";
import { Button } from "../../shared/ui/Button";
import { ConfirmDialog } from "../../shared/ui/ConfirmDialog";
import {
  categories,
  getEntry,
  listEntries,
  mutateEntry,
  type Category,
  type Content,
  type Detail,
  type Entry,
} from "./entriesApi";
import styles from "./LongTermMemoryPage.module.css";

/** 展示单条记忆并持有其草稿；版本冲突时必须先核对最新正文。 */
function EntryCard({ entry, onSaved }: { entry: Entry; onSaved: () => void }) {
  const [detail, setDetail] = useState<Detail | null>(null);
  const [draft, setDraft] = useState(entry.content);
  const [chains, setChains] = useState("");
  const [pairs, setPairs] = useState("");
  const [tags, setTags] = useState("");
  const [conflict, setConflict] = useState(false);
  const [remove, setRemove] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const retry = useRef({ signature: "", id: "" });

  /** 初次编辑从当前版生成草稿；并发冲突后重新取版时保留用户输入。 */
  async function inspect(keepDraft = false) {
    setBusy(true);
    setError("");
    try {
      const next = await getEntry(entry.memory_id);
      setDetail(next);
      setConflict(false);
      if (!keepDraft) {
        const content = next.entry.content;
        setDraft(content);
        setChains(content.metadata.chains.join(", "));
        setTags(content.metadata.entity_tags.join(", "));
        setPairs(
          content.metadata.entities
            .map((e) => e.chain + ":" + e.address)
            .join("\n"),
        );
      }
    } catch (e) {
      setError(asApiError(e).message);
    } finally {
      setBusy(false);
    }
  }

  /** 原样重试保持操作号，正文或版本改变则分配新的操作号。 */
  async function submit(deleting: boolean) {
    if (!detail || busy || conflict) return;
    setBusy(true);
    setError("");
    try {
      const words = (s: string) =>
        s
          .split(/[,，]/)
          .map((v) => v.trim())
          .filter(Boolean);
      const entities =
        !deleting && pairs.trim()
          ? pairs
              .trim()
              .split(/\r?\n/)
              .map((line) => {
                const match = /^([a-z][a-z0-9_-]*):(0x[a-fA-F0-9]{40})$/.exec(
                  line.trim(),
                );
                if (!match?.[1] || !match[2])
                  throw new Error("每行填写一组链和完整地址，如 bsc:0x…");
                return { chain: match[1], address: match[2] };
              })
          : [];
      const content: Content | undefined = deleting
        ? undefined
        : {
            ...draft,
            metadata: {
              chains: words(chains),
              entity_tags: words(tags),
              entities,
            },
          };
      const signature = JSON.stringify([detail.entry.version, content]);
      if (retry.current.signature !== signature)
        retry.current = { signature, id: crypto.randomUUID() };
      await mutateEntry(detail.entry, retry.current.id, content);
      onSaved();
    } catch (e) {
      const problem = asApiError(e);
      setError(
        problem.code === "unexpected_error" && e instanceof Error
          ? e.message
          : problem.message,
      );
      if (problem.code === "memory_changed") setConflict(true);
    } finally {
      setBusy(false);
      setRemove(false);
    }
  }

  return (
    <article className={styles.card}>
      <small>
        {categories[entry.content.category]} · 第{" "}
        {detail?.entry.version ?? entry.version} 版
      </small>
      <p>{detail?.entry.content.text ?? entry.content.text}</p>
      {!detail && (
        <Button
          variant="secondary"
          loading={busy}
          onClick={() => void inspect()}
        >
          查看详情
        </Button>
      )}
      {detail && (
        <>
          <div>
            {detail.entry.origin === "manual" ? "手动保存" : "自动提取"}
            {detail.entry.source_detached && " · 原会话已删除"}
          </div>
          {detail.sources.map((s, i) => (
            <blockquote key={i}>
              {s.quote}{" "}
              <Link to={"/chat/" + s.conversation_id}>查看原会话</Link>
            </blockquote>
          ))}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void submit(false);
            }}
          >
            <fieldset disabled={busy}>
              <legend>更正记忆</legend>
              <label>
                记忆正文
                <textarea
                  required
                  maxLength={2000}
                  value={draft.text}
                  onChange={(e) => setDraft({ ...draft, text: e.target.value })}
                />
              </label>
              <label>
                类别
                <select
                  value={draft.category}
                  onChange={(e) =>
                    setDraft({ ...draft, category: e.target.value as Category })
                  }
                >
                  {Object.entries(categories).map(([k, v]) => (
                    <option key={k} value={k}>
                      {v}
                    </option>
                  ))}
                </select>
              </label>
              <details>
                <summary>链、地址与标签</summary>
                <label>
                  链（逗号分隔）
                  <input
                    value={chains}
                    onChange={(e) => setChains(e.target.value)}
                  />
                </label>
                <label>
                  链与地址（每行一组，格式为 bsc:0x…）
                  <textarea
                    value={pairs}
                    onChange={(e) => setPairs(e.target.value)}
                  />
                </label>
                <label>
                  标签（逗号分隔）
                  <input
                    value={tags}
                    onChange={(e) => setTags(e.target.value)}
                  />
                </label>
              </details>
              <div className={styles.actions}>
                <Button type="submit" disabled={conflict || !draft.text.trim()}>
                  保存更正
                </Button>
                <Button variant="secondary" onClick={() => setDetail(null)}>
                  收起
                </Button>
                <Button
                  variant="danger"
                  disabled={conflict}
                  onClick={() => setRemove(true)}
                >
                  删除记忆
                </Button>
              </div>
            </fieldset>
          </form>
        </>
      )}
      {error && <p role="alert">{error}</p>}
      {conflict && (
        <Button variant="secondary" onClick={() => void inspect(true)}>
          核对最新版本并保留草稿
        </Button>
      )}
      <ConfirmDialog
        open={remove}
        title="删除这条长期记忆？"
        confirmLabel="确认删除"
        variant="danger"
        loading={busy}
        onCancel={() => setRemove(false)}
        onConfirm={() => void submit(true)}
      >
        删除后，新对话将不再引用这条记忆。已有聊天记录会保留。
      </ConfirmDialog>
    </article>
  );
}

/** 类别或刷新批次切换时重新挂载列表，忽略已卸载列表的迟到响应。 */
function Entries({
  category,
  refresh,
}: {
  category: string;
  refresh: () => void;
}) {
  const [rows, setRows] = useState<Entry[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    listEntries(category)
      .then((page) => {
        if (active) {
          setRows(page.entries);
          setCursor(page.next_cursor);
        }
      })
      .catch((e) => {
        if (active) setError(asApiError(e).message);
      })
      .finally(() => {
        if (active) setBusy(false);
      });
    return () => {
      active = false;
    };
  }, [category]);
  /** 后续页面追加在现有列表，读取失败仍保留已有条目。 */
  async function more() {
    if (!cursor || busy) return;
    setBusy(true);
    setError("");
    try {
      const page = await listEntries(category, cursor);
      setRows([...rows, ...page.entries]);
      setCursor(page.next_cursor);
    } catch (e) {
      setError(asApiError(e).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      {busy && <p role="status">正在读取记忆…</p>}
      {error && (
        <p role="alert">
          {error}{" "}
          <Button variant="secondary" onClick={refresh}>
            刷新
          </Button>
        </p>
      )}
      {!busy && !error && !rows.length && <p>当前没有符合条件的长期记忆。</p>}
      {rows.map((entry) => (
        <EntryCard key={entry.memory_id} entry={entry} onSaved={refresh} />
      ))}
      {cursor && (
        <Button variant="secondary" disabled={busy} onClick={() => void more()}>
          查看更多
        </Button>
      )}
    </>
  );
}

/** 受登录路由保护的设置入口；筛选默认显示所有类别。 */
export function LongTermMemoryPage() {
  const { state } = useAuth();
  return state.status === "authenticated" ? (
    <OwnedMemoryPage key={state.account.user_id} />
  ) : null;
}

/** 切换账号时丢弃旧账户的列表、草稿和在途返回值。 */
function OwnedMemoryPage() {
  const [category, setCategory] = useState("");
  const [revision, setRevision] = useState(0);
  return (
    <main className={styles.page}>
      <Link to="/settings">返回设置</Link>
      <h1>长期记忆</h1>
      <label>
        筛选类别
        <select value={category} onChange={(e) => setCategory(e.target.value)}>
          <option value="">全部类别</option>
          {Object.entries(categories).map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>
      </label>
      <Entries
        key={category + revision}
        category={category}
        refresh={() => setRevision((v) => v + 1)}
      />
    </main>
  );
}
