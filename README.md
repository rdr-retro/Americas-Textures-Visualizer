# Americas Textures Visualizer

Visor local de texturas en contenedores **RDS5/ETPF** con des-swizzle AMD
Gfx10 y decodificación BCPack (BC1, BC3, BC4, BC5, BC6H y BC7). Está pensado
para inspeccionar una copia instalada sin modificarla: **solo lee** los
archivos, no extrae texturas al workspace y no escribe en la carpeta de datos.

Requiere Python 3.10 o posterior y Pillow.

```bash
python3 -m pip install -r requirements.txt
python3 texture_viewer.py --game-folder '/ruta/a/tu/copia'
```

También se puede abrir directamente `python3 texture_viewer.py` y elegir la
carpeta desde la interfaz. La CLI `texture_optimizer.py view` ofrece las mismas
opciones e incluye un autoselftest sin datos del juego:

```bash
python3 texture_optimizer.py view --selftest
python3 texture_optimizer.py view --game-folder '/ruta/a/tu/copia' --list
```

## Qué muestra

- Catálogo completo de packs `.ttpf` en orden, con índice, pack, tamaño,
  formato DXGI, número de mips, tile mode y número de slices.
- Mip 0 siempre que es legible; el estado indica el mip elegido cuando el
  nivel completo no está disponible.
- Layouts 2D, arrays, cubemaps y volúmenes 3D, con mip tail y madurez de
  copias de cubemap.
- Des-swizzle de tiles de 4 KiB y 64 KiB para elementos de 1, 2, 4, 8 y 16
  bytes, incluido el patrón 3D `S3`.
- BCPack con modelos rANS y tablas públicas/fitted. BC1 es byte-exacto frente
  al oráculo público.

## Límites

Es una herramienta de inspección, no un optimizador de render ni un
reempaquetador. No reduce resolución, no reescribe texturas y no promete
mejoras de FPS. Los formatos BC3/BC4/BC5/BC6H/BC7 usan tablas ajustadas
publicadas: salvo BC1, no se garantiza igualdad byte a byte con un codificador
propietario. Los packs con cabecera dañada se omiten con un aviso.

## Contenido del repositorio

Solo código, tablas numéricas públicas/fitted y documentación. **No incluye**
archivos de datos del juego, texturas extraídas, capturas de pantalla ni datos
protegidos. Consulta `NOTICE.md` para los créditos de las referencias
utilizadas.
