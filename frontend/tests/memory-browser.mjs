/** 第九步可选真实浏览器验收，由 Python 夹具从标准输入传入临时账号 Cookie。 */
import fs from "node:fs";
import process from "node:process";
import console from "node:console";
import { createRequire } from "node:module";

// Playwright 由运行验收的机器提供；从指定安装目录或本地包名解析。
const loadBrowser = createRequire(import.meta.url);
const { chromium } = loadBrowser(process.env.CHAINSCOPE_PLAYWRIGHT || "playwright");
async function run() {
  const { origin, pin, cookie, phase } = JSON.parse(fs.readFileSync(0, "utf8"));
  const browser = await chromium.launch({
    channel: "chromium",
    executablePath: process.env.CHAINSCOPE_CHROMIUM || undefined,
    args: ["--ignore-certificate-errors-spki-list=" + pin],
  });
  try {
    const context = await browser.newContext();
    await context.addCookies([
      {
        name: "__Host-chainscope_session",
        value: cookie,
        url: origin,
        secure: true,
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);
    const page = await context.newPage();
    page.setDefaultTimeout(15000);
    if (phase === "edit" || phase === "delete") {
      await page.goto(origin + "/settings");
      await page.getByRole("link", { name: "管理长期记忆" }).click();
      await page.getByRole("button", { name: "查看详情" }).click();
      if (phase === "edit") {
        await page.getByRole("link", { name: "查看原会话" }).waitFor();
        await page
          .getByLabel("记忆正文")
          .fill("做 BSC 地址研究时，我的默认回看窗口为最近 14 天。");
        await page.getByRole("button", { name: "保存更正" }).click();
        await page.getByText("第 2 版", { exact: false }).waitFor();
      } else {
        await page.getByRole("button", { name: "删除记忆" }).click();
        await page.getByRole("button", { name: "确认删除" }).click();
        await page.getByText("当前没有符合条件的长期记忆。").waitFor();
      }
    } else {
      await page.goto(origin + "/research/new");
      const question =
        phase === "add"
          ? "请记住，以后做 BSC 地址研究时，我的默认回看窗口是最近 7 天。"
          : "根据已经保存的研究偏好，我做 BSC 地址研究的默认回看窗口是多少天？没有相关记忆就直说。";
      await page
        .getByPlaceholder("提出问题，或粘贴地址、合约、交易哈希…")
        .fill(question);
      const response = page.waitForResponse(
        (r) => r.url().endsWith("/turns") && r.request().method() === "POST",
      );
      await page.getByRole("button", { name: "发送", exact: true }).click();
      const stream = await response;
      if (!stream.ok()) throw Error("聊天入口状态 " + stream.status());
      await page
        .getByRole("button", { name: "停止回复" })
        .waitFor({ state: "hidden", timeout: 110000 });
      const snapshot = await page.evaluate(
        async (url) => (await globalThis.fetch(url)).json(),
        stream.url().replace(/\/turns$/, ""),
      );
      const message = snapshot.messages.at(-1);
      if (message?.status !== "completed")
        throw Error("保存的回复状态 " + message?.status);
      const last = { text: message.content };
      // 只输出真假与合成回答中的天数，不写 Cookie、提示词或供应商返回全文。
      const days = phase === "first" ? "7" : "14";
      if (["first", "updated"].includes(phase) && !last.text.includes(days))
        throw Error("回复没有预期的天数");
      if (phase === "deleted" && /(?:7|14)\s*天/.test(last.text))
        throw Error("删除后仍声称有旧天数");
      await page
        .getByText(last.text, { exact: true })
        .first()
        .waitFor()
        .catch(async () => {
          if (
            !(await page.locator("main, body").last().innerText()).includes(
              last.text.slice(0, 8),
            )
          )
            throw Error("网页未显示正文");
        });
    }
  } finally {
    await browser.close();
  }
}
run().catch((e) => {
  console.error(e.message.split("\n")[0].slice(0, 180));
  process.exitCode = 1;
});
