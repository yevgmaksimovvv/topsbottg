// Some stale responses intentionally leave no UI change. Mark the next frame
// after the fixture's response has been consumed and its promise handlers ran.
export function installResponseCheckpoints(page) {
  return page.addInitScript(() => {
    const nativeFetch = window.fetch;
    window.__responseCheckpoints = new Set();
    window.fetch = async (...args) => {
      const response = await nativeFetch(...args);
      const checkpoint = response.headers.get("x-test-checkpoint");
      if (!checkpoint) return response;

      const mark = () => requestAnimationFrame(() => window.__responseCheckpoints.add(checkpoint));
      if ([503, 204].includes(response.status)) {
        mark();
      } else {
        const json = response.json.bind(response);
        response.json = async () => {
          try {
            return await json();
          } finally {
            mark();
          }
        };
      }
      return response;
    };
  });
}

export function waitForResponseCheckpoint(page, id) {
  return page.waitForFunction((checkpoint) => window.__responseCheckpoints.has(checkpoint), id);
}
