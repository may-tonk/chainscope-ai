/** 长期记忆页面的类型与 API。用户身份由会话 Cookie 提供，写请求共用 CSRF。 */
import { apiRequest } from "../../shared/api/client";

export const categories = {
  preference: "偏好与习惯",
  focus: "关注重点",
  research_background: "研究背景",
};
export type Category = keyof typeof categories;
export interface Content {
  text: string;
  category: Category;
  metadata: {
    chains: string[];
    entities: { chain: string; address: string }[];
    entity_tags: string[];
  };
}
export interface Entry {
  memory_id: string;
  version: number;
  origin: "automatic" | "manual";
  source_detached: boolean;
  content: Content;
}
export interface Detail {
  entry: Entry;
  sources: { conversation_id: string; quote: string }[];
}
const base = "/api/memory/entries";

/** 按不可变游标查询本人当前条目，可选类别由服务端过滤。 */
export function listEntries(category: string, cursor?: string) {
  const params = new URLSearchParams();
  if (category) params.set("category", category);
  if (cursor) params.set("after", cursor);
  return apiRequest<{ entries: Entry[]; next_cursor: string | null }>(
    "GET",
    base + "?" + params,
  );
}

/** 详情读取当前版本和仍有权限的原文引证。 */
export function getEntry(id: string) {
  return apiRequest<Detail>("GET", base + "/" + id);
}

/** 网络失败重试时复用调用方生成的操作号和预期版本。 */
export function mutateEntry(
  entry: Entry,
  operation: string,
  content?: Content,
) {
  const action = content ? "correct" : "delete";
  return apiRequest("POST", base + "/" + entry.memory_id + "/" + action, {
    operation_id: operation,
    expected_version: entry.version,
    content,
  });
}
