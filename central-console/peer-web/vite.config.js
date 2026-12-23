// 빌드 결과는 central-console/dbops_console/server.py 가 같은 출처(127.0.0.1)에서 제공한다. 외부 CDN·폰트 없음
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  base: "/peer/",
  // 일반 asset 인라인 비활성. Cloudscape 내부 data URI는 /peer/ 전용 CSP에서 허용.
  build: { outDir: "dist", emptyOutDir: true, sourcemap: false, chunkSizeWarningLimit: 4000, assetsInlineLimit: 0 },
});
