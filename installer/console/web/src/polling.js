// 조회만 재시도한다. 실행·취소 요청은 결과를 확인하기 전 중복 전송하지 않는다.
export function startPolling({
  read, onData, onRecovered = () => {}, onTransientError = () => {}, onError = () => {},
  interval = 2000, shouldContinue = () => true,
}) {
  let stopped = false;
  let timer;
  let failures = 0;
  const schedule = (delay) => { timer = setTimeout(tick, delay); };
  async function tick() {
    let value;
    try {
      value = await read();
    } catch (error) {
      if (stopped) return;
      if (!error.retryable) {
        onError(error);
        return;
      }
      failures += 1;
      onTransientError(error);
      schedule(Math.min(30000, interval * 2 ** Math.min(failures, 4)));
      return;
    }
    if (stopped) return;
    failures = 0;
    onRecovered();
    onData(value);
    if (shouldContinue(value)) schedule(interval);
  }
  tick();
  return () => { stopped = true; clearTimeout(timer); };
}
