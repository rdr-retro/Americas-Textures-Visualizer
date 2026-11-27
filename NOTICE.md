# Avisos y referencias

Este proyecto contiene código propio y tablas numéricas públicas o ajustadas.
No contiene assets, capturas ni datos procedentes de una instalación local.

Las implementaciones y layout se basan en documentación pública y referencias
de código abierto:

- Documentación pública de contenedores RDS5/ETPF, modelos rANS y tablas
  BCPack.
- SixNG (`sixng-core`): layouts AMD Gfx10 de 2D, arrays, cubemaps y volúmenes,
  y la semántica de BC7. Sus tablas públicas sirvieron como oráculo temporal;
  no se vendoriza el repositorio.
- Pillow: decodificación de bloques BCn a RGBA.

Las tablas `bcpack-tables.json` y `bcpack-fitted-tables.json` son datos
numéricos derivados de esas referencias públicas y de ajustes sobre mips
vecinos; no son contenido extraído de una instalación local.
