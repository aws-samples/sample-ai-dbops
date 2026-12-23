// 빌드 결과는 console/server.py 가 같은 출처(127.0.0.1)에서 제공한다. 외부 CDN·폰트 없음
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { fileURLToPath, URL } from "node:url";

export default defineConfig({
  plugins: [react()],
  base: "/",
  resolve: {
    alias: {
      "@installer-ui": fileURLToPath(new URL("../../../installer/console/web/src", import.meta.url)),
      "@central-ui": fileURLToPath(new URL("../../../central-console/peer-web/src", import.meta.url)),
    },
    // 다른 패키지의 화면을 직접 가져오더라도 React와 Cloudscape는 한 인스턴스만 쓴다.
    dedupe: ["react", "react-dom", "@cloudscape-design/components", "@cloudscape-design/chat-components",
      "@cloudscape-design/global-styles", "@cloudscape-design/design-tokens"],
  },
  // 폰트·이미지를 data: URI 로 넣지 않는다 (CSP font-src/img-src 를 'self' 로 유지)
  build: { outDir: "dist", emptyOutDir: true, sourcemap: false, chunkSizeWarningLimit: 4000, assetsInlineLimit: 0 },
});
