// 発表の時刻に、GitHub の「日程の更新」を動かす合図を送る（Cloudflare Workers）。
// GitHub の定時実行は数時間遅れることがあるため、時刻どおりに動く外から起こす。
// 数値を読むのは GitHub の側で、ここでは時刻を見て合図を送るだけ。

const REPO = 'SW-strike/souba-no-meguri-data';
const RELEASES = `https://raw.githubusercontent.com/${REPO}/main/releases.json`;
const DISPATCH = `https://api.github.com/repos/${REPO}/actions/workflows/update.yml/dispatches`;
// 発表から何分後に確かめるか。数値がそろったあとの合図では、GitHub の側は取得元を読まない。
export const WAITS = [1, 3, 5, 8, 12, 20, 35, 60, 120, 240];
// 毎日の確認（日本時間 6:17）。
const DAILY = 21 * 60 + 17;

/** この分に送る合図の中身。送らないときは null。 */
export function signal(time, releases) {
  const minute = Math.floor(time / 60000);
  if (releases.some((at) => WAITS.includes(minute - Math.floor(Date.parse(at) / 60000)))) return { results: 'true' };
  return minute % 1440 === DAILY ? {} : null;
}

export async function run(time, env) {
  let releases = [], failure = null;
  try {
    const answer = await fetch(RELEASES, { cf: { cacheTtl: 900, cacheEverything: true } });
    if (!answer.ok) throw new Error(`発表時刻の一覧を読めません: HTTP ${answer.status}`);
    releases = (await answer.json()).releases;
  } catch (error) {
    // 一覧が読めなくても、毎日の確認の合図は送る。
    failure = error;
  }
  const inputs = signal(time, releases);
  if (inputs) {
    const answer = await fetch(DISPATCH, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${env.GITHUB_TOKEN}`,
        Accept: 'application/vnd.github+json',
        'User-Agent': 'souba-no-meguri-trigger',
      },
      body: JSON.stringify({ ref: 'main', inputs }),
    });
    if (!answer.ok) throw new Error(`合図を送れません: HTTP ${answer.status}`);
    console.log('合図を送りました', JSON.stringify(inputs));
  }
  if (failure) throw failure;
  return inputs;
}

export default {
  async scheduled(controller, env) {
    await run(controller.scheduledTime, env);
  },
};
