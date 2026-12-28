import { createHash } from 'node:crypto';
import { readdir, readFile, writeFile } from 'node:fs/promises';
import { dirname, posix, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

const configDir = dirname(fileURLToPath(import.meta.url));

function canvasPackageManifest(): Plugin {
  return {
    name: 'rivulet-canvas-package-manifest',
    async closeBundle() {
      const outputDir = resolve(configDir, '../rivulet/canvas/static');
      const collected: Array<{ path: string; bytes: number; sha256: string }> = [];
      let totalBytes = 0;

      async function collect(directory: string): Promise<void> {
        for (const entry of await readdir(directory, { withFileTypes: true })) {
          const absolute = resolve(directory, entry.name);
          if (entry.isDirectory()) {
            await collect(absolute);
            continue;
          }
          if (!entry.isFile()) continue;
          const relativePath = posix.join(
            ...absolute.slice(outputDir.length + 1).split(/[\\/]/),
          );
          if (relativePath === 'manifest.json') continue;
          const content = await readFile(absolute);
          totalBytes += content.byteLength;
          collected.push({
            path: relativePath,
            bytes: content.byteLength,
            sha256: createHash('sha256').update(content).digest('hex'),
          });
        }
      }

      await collect(outputDir);
      collected.sort((a, b) => a.path.localeCompare(b.path));
      await writeFile(
        resolve(outputDir, 'manifest.json'),
        `${JSON.stringify({
          available: true,
          version: 'rivulet-canvas/3.4',
          files: collected,
          total_bytes: totalBytes,
        }, null, 2)}\n`,
        'utf8',
      );
    },
  };
}

export default defineConfig({
  plugins: [react(), canvasPackageManifest()],
  publicDir: 'public',
  base: '/v3/canvas/',
  build: {
    outDir: '../rivulet/canvas/static',
    emptyOutDir: true,
    sourcemap: false,
    minify: 'esbuild',
  rollupOptions: {
    input: {
      main: resolve(configDir, 'index.html'),
    },
    output: {
        entryFileNames: 'assets/[name]-[hash].js',
        chunkFileNames: 'assets/[name]-[hash].js',
        assetFileNames: 'assets/[name]-[hash][extname]',
      },
    },
  },
});
