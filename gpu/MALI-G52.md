<!-- SPDX-License-Identifier: GPL-3.0-or-later -->
# Informe técnico: aceleración GPU en la Mali-G52 MC2 (rama `experimental/mali-g52`)

Dispositivo: Redmi 13X, MediaTek MT6768, Mali-G52 MC2, Android 16, Vulkan 1.3.278, driver ARM 49.1.0.
Estado: **etapa cerrada. La GPU no funciona todavía y nada se ha ejecutado en la Mali.** Todo lo
verificado abajo es compilación, tests unitarios y simulación por CPU en CI (GitHub Actions, fork).
No se ha tocado `main`; `origin` (tiann/iDroid) no recibe nada.

## 1. Lo implementado y verificado

| Commit (fork) | Qué | Verificación |
|---|---|---|
| 22eec39 | Parche 0038: el workgroup del *small floor* pasa de 512 (arbitrario) a 256, el mayor del propio runtime (`GRID_TILE_THREADS`), con aserción en compilación. Los 384 de la Mali lo cumplen. `Gpu.java`: el small floor es opt-in en teléfonos (archivo `gpu-small-floor` en el home). `scripts/gpu-floor-check.py`: verificador de floor contra un perfil `vulkaninfo --json` | 51 tests de floor en CI (incl. 3 nuevos de 384 hilos); verificador probado con RTX 5080 (pasa), perfil bajo el floor (falla) y la Mali |
| 728f223 | Workflow `mali-g52.yml` (solo en la rama y a mano) y `gpu/profiles/mali-g52-mc2.json` | CI verde |
| 208d635 | Parche 0039: `FunctionBuilder::waterfall` (bucle estructurado sobre un índice divergente: una ronda por valor distinto, solo con sus invocaciones activas) | 2 tests en el intérprete SPIR-V de CPU (subgrupos de 16/32/64; índice uniforme = 1 ronda) |
| 5962ace | `scripts/ci-annotate.sh`: los resultados de test aparecen como anotaciones legibles | — |
| 70f23df | Parche 0040: `slot_capacity(profile)`, tamaño de cada array heap bajo los límites por etapa | 1 test: lavapipe editado a 256/21/128 da 256/21/128; sin editar da los tamaños actuales. Serie de 40 parches compila commit a commit |

Ejecutado: compilación y tests en `ubuntu-24.04`. Simulado: intérprete SPIR-V en CPU, perfil editado de lavapipe.
Pendiente en hardware real: todo lo demás.
`slot_capacity` y `waterfall` aún no los usa ningún camino de producto: son piezas del diseño futuro.

Resultado del verificador sobre tu perfil real: **floor completo FALLA (26), small floor FALLA (22)**;
los límites de cómputo pasan.

## 2. Límites reales de la Mali que bloquean el diseño actual

| Límite / feature (Mali-G52) | Valor | Lo que el diseño actual declara |
|---|---|---|
| `maxPerStageDescriptorSampledImages` | 256 | arrays de 65.536 (texturas) y hasta 4 × 65.536 con segundos planos |
| `maxPerStageDescriptorStorageImages` | 21 | 3 × 65.536 (storage, elementos de nivel, storage texel buffers) |
| `maxPerStageDescriptorSamplers` | 128 | 3 × 2 × 4.000 |
| `maxPerStageResources` | 570 | — |
| límites por set | 1536 / 126 / 768 | — |
| `maxBoundDescriptorSets` / push constants | 7 / 256 | caben |
| `descriptorIndexing`, `runtimeDescriptorArray`, partially bound | false | requeridos |
| update-after-bind (todos los tipos; `maxUpdateAfterBindDescriptorsInAllPools` = 0) | false | todos los arrays heap son `UPDATE_AFTER_BIND` |
| indexado no uniforme (sampled / storage image / texel buffers) | false | `heap_element` usa `access_chain_non_uniform` |
| `depthClamp`, `shaderClipDistance`, `multiViewport`, `shaderOutputLayer`, `multiDrawIndirect` | false | `depthClamp` lo exige el floor pequeño |
| `shader*ArrayDynamicIndexing`, `bufferDeviceAddress`, `timelineSemaphore`, `shaderInt64`, `shaderFloat16`, `dualSrcBlend`, `logicOp`, `shaderOutputViewportIndex`, `pipelineRobustness` | true | útiles |
| `robustness2` / `robustImageAccess2`, `VK_EXT_descriptor_buffer` | no constan / no hay | — |

Causa raíz: en el diseño actual el ID de recurso del guest **es** el índice del array en todos los
caminos (slots de textura, samplers identity, segundos planos, attachments leídos en sitio, texel
buffers, texturas heap; `docs/RESOURCE-ID.md`, `pipeline/link.rs::identity_set`, `runtime/arrays.rs`).
Con 21 storage images por etapa no hay forma de dimensionar esos arrays a la Mali: ni siquiera
comprimiendo el rango de IDs. Los 22 fallos del small floor son 14 features (13 de descriptor
indexing + `depthClamp`) y 8 límites de update-after-bind. Bajar límites en el verificador no es una opción
(restricción tuya) y no resolvería nada: el hardware no tiene esos descriptores.

La condición de las reglas del propietario (`work/src/metal2vulkan/AGENTS.md`): una sola ruta por dispositivo,
solo 15 segundas formas permitidas por consulta Vulkan, "nunca una segunda forma permanente tras un
interruptor". Un modo sin bindless sería la forma nº 16: probablemente no se aceptaría en upstream y viviría
como bifurcación mantenida por ti.

## 3. Qué habría que modificar para una tabla de residencia por encoder

Lectura por `grep` y por encima; no auditado en profundidad.

Ya existe: `reims-vgpu` registra `useResource`/`useHeap` (`rt_platform/render.rs` ~560-570, `compute.rs`,
`recorder.rs`), y trata como declarados los recursos que nombra un argument buffer. Una textura ligada
por slot (`setFragmentTexture`) se conoce al codificar.

Cambios necesarios:
1. **`metal2vulkan-runtime`** (la parte mayor): reemplazar el set 1 global y persistente (`arrays.rs`,
   2182 líneas) por un set por encoder, dimensionado con `slot_capacity`, escrito antes del enlace, más
   una tabla `ID → slot` en un buffer accesible por dirección (`bufferDeviceAddress` sí existe).
   Rechazo tipado si un encoder declara más de 256 sampled / 21 storage / 128 samplers.
2. **`reims-vgpu` (`rt_platform/render.rs`, `compute.rs`, `heap.rs`, `texture.rs`, `recorder.rs`)**:
   reunir por encoder el conjunto de recursos efectivamente alcanzables (slots + `useResource(s)` +
   `useHeap` + contenido de argument buffers) y pasarlo al runtime al abrir/cerrar el encoder; `gpu_resource_id`
   sigue siendo el índice de identidad y la tabla de slots lo traduce.
3. **Traductor** (`lower/texture`, `lower/sampler`, `pipeline/link.rs`): arrays de tamaño fijo en vez de
   `runtimeDescriptorArray`, lookup por tabla en vez de `ID = índice`, `waterfall` alrededor de cada acceso de
   índice divergente; capa de refusals y `docs/REFUSALS.md` regenerado.
4. Floor: hacer opcionales las 14 features de descriptor indexing/`depthClamp` y sustituir los
   8 límites update-after-bind por los límites normales de la etapa.

Riesgo no medido: cuántos recursos declara realmente cada encoder del compositor y de las apps. Si
superan 256/21/128 con frecuencia, el diseño no es viable sin evicción/reescritura dentro del encoder.

## 4. Pruebas de concepto mucho menores (antes de invertir semanas)

Orden recomendado, cada una puede descartar el proyecto:

- **G0 — medir la demanda (días).** Contadores en `reims-vgpu` por encoder: texturas sampled, storage y
  samplers distintos (slots + `useResource(s)` + argument buffers), con el máximo y el percentil por frame
  en un arranque real. Si el máximo supera 256/21/128 en el uso normal, el diseño muere aquí.
  Pendiente de confirmar: si esos contadores se ejecutan con el render por CPU o necesitan el camino GPU
  (en ese caso hay que medirlo en otro dispositivo donde la GPU funcione).
- **G1 — spike en la Mali (~1 semana).** Un binario Android pequeño (C, NDK, construido en CI; los runners de
  GitHub traen el NDK) que ejecutas en Termux y que comprueba en el driver real: arrays de 256 sampled / 16
  storage / 128 samplers sin update-after-bind, un descriptor set reescrito por envío, tabla de slots por
  buffer device address, `waterfall` con `subgroupBroadcastFirst` y lectura de vuelta. Valida el
  comportamiento del driver (subgrupos de Mali, límites reales), no el compositor.
- **G2 — un shader real por el traductor (~1-2 semanas).** Una textura heap pasada por la lowering con
  tabla y waterfall, ejecutada en lavapipe con un perfil restringido a los límites de la Mali (el repo ya
  tiene `runtime_restriction` en `metal2vulkan-validation`).
- **Criterio de seguir:** G0 dentro de los límites en uso normal **y** G1 correcto en tu teléfono. Solo entonces
  merece la pena el rediseño de las secciones 3.1-3.4.

## 5. Infraestructura que falta para compilar y generar el APK

- `.github/workflows/apk.yml` corre en un runner con etiqueta **`xcode-27`** (macOS con Xcode 27.2.app,
  `xcrun --sdk iphoneos`), NDK `29.0.14206865`, y construye Turnip, el *Metal bundle* (arm64e para iOS, con
  `xcrun clang`; `scripts/build-gpu.sh`) y la librería de `reims-vgpu`. Tu fork no tiene ese runner, así que el
  APK completo no se puede construir allí. Lo que sí corre en Linux: la serie de parches y los tests (ya en CI).
- Opciones, sin verificar: (a) un runner macOS propio o alquilado con Xcode 27.2; (b) comprobar si GitHub
  ofrece una imagen macOS con ese Xcode (no lo he comprobado); (c) reutilizar el bundle de Metal de
  una build upstream, ya que es código del lado iOS y no depende de la GPU de Android — hay que confirmar que
  se publica como artefacto y que `build-apk.sh` lo acepta.
- Turnip es el driver de Adreno; en una Mali se usaría el `libvulkan` del sistema. No he comprobado cómo
  `gpu-host` elige el driver.
- Toolchain pinneado: `nightly-2026-11-03` (`rust-toolchain.toml`). Mi entorno de trabajo no puede
  descargarlo ni usar crates.io, así que todo compila solo en Actions, y yo solo leo anotaciones de CI,
  no los logs.
- Para instalar una APK experimental: firma (clave de depuración basta) y, para probar la GPU, un build que
  incluya el modo con slots, que aún no existe.

## Base para investigaciones futuras

Rama `experimental/mali-g52` del fork, parches `gpu/patches/metal2vulkan/0038-0040`, workflow
`mali-g52.yml`, `scripts/gpu-floor-check.py`, `scripts/ci-annotate.sh` y el perfil `gpu/profiles/mali-g52-mc2.json`.
Reproducir el estado del verificador: `python3 -I scripts/gpu-floor-check.py gpu/profiles/mali-g52-mc2.json`.

## Estado de G0 (añadido después del informe)

Implementado: parche `reims-vgpu` 0021 (`rt_platform/demand.rs`). Por encoder cuenta las texturas distintas
ligadas a slots o declaradas en lectura, los samplers, las texturas declaradas en escritura (`useResources`
con usage de escritura) y los buffers y heaps declarados; al terminar el encoder suma por tipo (render/compute) y
`diag::write` imprime `reims-vgpu: rt-diag demand: ...` con máximos y cuántos encoders superan 256 / 128 / 21.
Verificado: compila (serie de parches en CI, 21/21). **No ejecutado.**

Limitaciones: solo corre en el camino `RtPlatform` (GPU por Vulkan); en la Mali ese camino no abre el dispositivo,
así que **este teléfono no puede medirlo**. Hace falta un dispositivo donde la GPU ya funcione y un build con el
parche, y el APK exige el runner macOS (sección 5). Los miembros de un heap no se cuentan: la cifra es una
cota inferior si el guest llega a texturas por heaps. Las texturas de slot escritas en el shader no se
distinguen de las leídas, así que "escritas" solo cubre las declaradas con `useResources`.
