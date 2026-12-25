# Contra qué protege VasakOS

Este documento dice qué defiende el sistema, con qué, y **qué no defiende
todavía**. Lo segundo importa tanto como lo primero: una política que sólo
enumera lo que funciona no le sirve a quien tiene que decidir si confiar.

Va junto a la [política de seguridad](SECURITY.md), que explica cómo reportar.

## Qué hay para proteger

| | dónde vive |
|---|---|
| Las contraseñas de la sesión | `vasak-keyring`, AES-256-GCM con derivación Argon2id |
| Las claves de SSH y de GPG | `~/.ssh`, `~/.gnupg`, y los agentes que firman con ellas |
| Los tokens que abren una cuenta sin segundo factor | `~/.netrc`, `~/.git-credentials`, `~/.npmrc`, `~/.aws`, `~/.kube`, `~/.config/gh` |
| La cámara, el micrófono y la pantalla | los dispositivos, PipeWire y el compositor |
| El disco, durante la instalación | `vasak-installer`, que corre como root |
| El teléfono conectado | `vasak-connect`, que lo expone al escritorio |

## De dónde puede venir el problema

Cinco entradas, en orden de cuánto se usan:

**Una aplicación que la persona instala.** Sobre todo un AppImage: se baja de
cualquier lado, no pasa por `pacman`, y corre con la cuenta de quien lo abre.

**Un cliente de Wayland.** Cualquier programa con acceso al compositor, esté
empaquetado o no.

**Un aparato que se enchufa.** Un teléfono por USB o por red: el número de
serie, el nombre del modelo y los nombres de paquete los elige él.

**Un disco ajeno.** Al instalar, `os-prober` **monta** las particiones que
encuentra para mirar qué hay adentro. Un pendrive preparado a mano es entrada
elegida por otro, leída por un proceso que corre como root.

**Una dependencia.** Cada aplicación del escritorio arrastra un árbol de
paquetes de Rust y de JavaScript que nadie de este proyecto escribió.

## Qué hace cumplir hoy

**AppArmor, y es lo único que de verdad bloquea.** Es independiente de cómo se
lance el programa: no hay forma de saltearlo abriendo la aplicación de otra
manera. El perfil de los AppImage niega **14 rutas** de credenciales —las claves,
el llavero, los tokens y los sockets de los agentes—, con `rwkl` y no `rwk`: sin
la `l` se puede crear un enlace duro desde afuera del directorio negado y leer
por ahí, y la valla queda en decorado.

Eso vino de una medición, no de una sospecha: con `file,` y `network,` —que el
perfil necesita— un AppImage podía leer `~/.ssh/id_ed25519` y mandarlo a donde
quisiera, y esa clave normalmente no tiene frase de paso.

**Todo lo que se bloquea se puede desbloquear**, desde el aviso o desde
Configuración. Es una regla del proyecto y no un detalle: un bloqueo sin salida
termina en alguien desactivando el mecanismo entero.

**Y el aviso llega.** Las denegaciones se leen del socket de auditoría del
kernel además del registro, porque el registro tiene cupo y descartaba el 96% —
medido: 42410 registros tirados contra 1672 que pasaban, en dos horas.

**Las decisiones se guardan contra el programa**, no contra la ventana que
preguntó, y quien pregunta se identifica por el ejecutable detrás de su pid.

## Contra qué **no** protege todavía

Seis cosas, abiertas y numeradas.

**Capturar la pantalla sin pasar por el portal.** El diálogo pregunta, pero un
cliente de Wayland no está obligado a usar el portal: puede hablarle al
compositor directo. Medido: un cliente supuestamente aislado sacó 313899 bytes
con `grim` y leyó 84822 bytes del portapapeles.
([vasak-permissions#27](https://github.com/Vasak-OS/vasak-permissions/issues/27))

**Cámara y micrófono por PipeWire.** El permiso se pregunta y se anota, y un
programa puede pedirle el nodo a PipeWire igual.
([vasak-desktop-settings#3](https://github.com/Vasak-OS/vasak-desktop-settings/issues/3))

**La mayoría de los perfiles del sistema están en modo aviso.** De los ~1048
instalados, sólo tres bloquean de verdad; el resto anota lo que habría impedido.
Son perfiles escritos afuera que nunca corrieron en VasakOS, y uno mal ajustado
no se ve como seguridad sino como un programa que dejó de andar. Ampliar la
tanda necesita una semana de diario primero.
([vasak-desktop-settings#2](https://github.com/Vasak-OS/vasak-desktop-settings/issues/2))

**El arranque no está firmado.** Hoy se instala con Secure Boot desactivado, lo
que deja fuera del alcance las manipulaciones previas al arranque.
([archiso#6](https://github.com/Vasak-OS/archiso/issues/6))

**El secreto por aplicación del portal, contra un proceso del mismo usuario.** El
backend del portal Secret de `vasak-keyring` le da a cada aplicación una clave
propia, e identifica a quien la pide por el ejecutable detrás de su pid, como el
resto del sistema. Un proceso del mismo usuario puede falsificar esa identidad
—`LD_PRELOAD` sobre el binario real del portal, la carrera por el nombre del bus
si el portal está caído, el override de su propia unidad de systemd— e impersonar
al portal para pedir la clave de otra aplicación. Hoy lo contiene AppArmor, que le
niega el socket del llavero a los AppImage —el adversario común—; el residuo es un
proceso no-AppImage que la persona corrió a mano.

Se evaluó cerrar ese residuo con una **etiqueta de AppArmor**: correr el portal
bajo un perfil propio y verificar su etiqueta por `SO_PEERSEC`. No alcanza, y se
midió en una VM:

- Un proceso del mismo usuario **sí puede ponerse esa etiqueta**: `aa-exec` no es
  `setuid` y asumir un perfil ya cargado es una restricción, que el núcleo
  permite sin privilegios.
- Atar un perfil al binario **no limpia el entorno** (`AT_SECURE` no se setea en
  el attachment desde un proceso sin confinar, ni en `complain` ni en `enforce`),
  así que `LD_PRELOAD` sobre el binario real del portal sigue inyectando con la
  etiqueta puesta.

Sólo un perfil que **confine** al portal en `enforce` —negar mapear ejecutable
fuera de los directorios de sistema y negarle re-ejecutarse— cerraría la
inyección, al precio de arriesgar romper el portal, y entonces la verificación en
el llavero sobraría. Así que este residuo se acepta como parte de «la persona que
decide mal»: la identificación por ejecutable se mantiene como mejor esfuerzo, no
peor que la del resto del sistema.
([vasak-keyring#78](https://github.com/Vasak-OS/vasak-keyring/issues/78), cerrado)

**El perfil de excepción de AppArmor es por máquina, no por usuario.** Cuando
alguien concede una excepción de hardware, `vasak-permissions` escribe un perfil
de excepción de AppArmor keyed sólo por la ruta del ejecutable, para toda la
máquina, mientras que la política de permisos es por-uid. La razón es del propio
AppArmor: engancha el perfil al ejecutable por su ruta en `exec()`, sin ninguna
dimensión por uid, así que un único archivo gobierna a todos los usuarios que
corren esa ruta y no hay forma de que el núcleo aplique uno distinto según quién
la ejecute.

El fix de [`vasak-permissions#137`](https://github.com/Vasak-OS/vasak-permissions/pull/137)
—que cierra el issue `vasak-permissions#131`— cerró el caso de la **pisada**:
antes, una edición de hardware de un usuario recomputaba ese perfil desde su sola
política y borraba los grants que otro usuario tenía para la misma ruta. Ahora el
perfil se recomputa como la **unión** de lo concedido por todos los uid con
política para esa ruta, así que la edición de uno ya no destruye la excepción de
otro —siempre que las políticas de los demás uid se puedan leer—: un `<uid>.json`
ilegible se saltea y su grant queda fuera de la unión (fail-closed, el perfil
queda más restrictivo, nunca concede de más), así que la edición de otro usuario
podría aplicar una unión sin esa excepción y retirarla.

Queda, sin embargo, un **residuo de confinamiento entre usuarios de la misma
máquina**: al ser la unión, el perfil global combina los grants de todos los uid y
puede quedar **más permisivo que la política de cualquier usuario por separado** —si
uno concede la cámara y otro el micrófono, el perfil levanta las dos, aunque ninguno
concedió ambas—. Si un usuario concede `Credentials` —o la cámara— a un ejecutable,
el perfil de esa ruta levanta esas negaciones para todos, y entonces otro usuario que
corra el mismo binario queda sin la negación de AppArmor que esperaba. No saltea
DAC —el proceso corre con el uid dueño y sólo alcanza lo que ese uid ya podía
leer—; lo que falta es esa negación. La decisión real por-uid la sigue tomando la
política del demonio al momento del pedido (el diálogo que pregunta y lo que se
guarda por uid); el perfil de AppArmor es sólo el backstop de los AppImage, no el
árbitro por usuario. Cerrar el residuo del todo exigiría un mecanismo de
confinamiento que distinga uid sobre una misma ruta, que AppArmor no ofrece.

Dos matices de la unión que conviene tener presentes:

- **Cuenta cualquier grant guardado, no sólo el de Configuración.** La unión mira
  la política por-uid, donde un «Permitir» del diálogo del agente (consentimiento
  ordinario, sin polkit) se guarda igual que una edición de Configuración (con
  polkit). Así, el consentimiento ordinario de un usuario a un ejecutable puede
  terminar en el perfil compartido cuando *otro* usuario dispara una reconciliación
  para esa ruta. Es una extensión de lo que ya pasaba —en la base, el propio
  consentimiento del editor ya entraba a su perfil—; la unión lo extiende a los
  demás uid. El demonio todavía no distingue un consentimiento que autorice la
  excepción compartida de uno que valga sólo para el chequeo por-uid.
- **Un «Denegar» no quita el grant de otro.** Como contracara de no pisar: si un
  usuario deniega un recurso para una ruta, su edición ya no borra el grant que
  otro usuario concedió; el perfil compartido conserva la unión. Para terminar la
  excepción compartida hay que retirar el último grant que la sostiene y que el
  demonio reconcilie esa ruta con éxito.

El refinamiento —marcar la procedencia de cada grant y unir sólo los autorizados
para la excepción compartida— queda como trabajo futuro, sin reabrir la decisión
de la unión.
([vasak-permissions#131](https://github.com/Vasak-OS/vasak-permissions/issues/131))

## Lo que este modelo deja explícitamente afuera

**Un atacante con root.** Nada de esto sobrevive a eso, y no pretende.

**El hardware y el firmware.** Sin Secure Boot no hay nada que decir sobre el
arranque; con él, tampoco cubriríamos el firmware.

**La persona que decide mal.** Si alguien le concede las credenciales a un
programa hostil desde el diálogo, el sistema hizo su trabajo: preguntó. Lo que
sí es responsabilidad nuestra es que la pregunta diga la verdad sobre **qué**
programa está pidiendo.

**El software que empaquetamos sin escribir** —el kernel, systemd, wayfire, los
paquetes de Arch—. Sus fallas van a su proyecto de origen. Sí es nuestra
responsabilidad **cómo lo configuramos**: una opción que debilita un componente
ajeno es problema de VasakOS.

## Cómo se sostiene

**Los analizadores que leen entrada elegida por otro tienen pruebas de
propiedad**, corriendo en cada push: el registro del kernel, el sondeo de discos
del instalador y el protocolo del teléfono.

**Las dependencias están fijadas.** Todo paquete se compila con `--locked`, así
que dos compilaciones del mismo commit dan el mismo binario — que es lo que hay
que poder afirmar cuando aparece una vulnerabilidad en una dependencia.

**Y hay comprobación automática en los 29 repositorios con código**, que hasta
hace poco no existía en ninguno.

## Qué falta de este documento

El proceso de CVE, que depende de tener por dónde avisar: hoy un arreglo de
seguridad llega cuando la persona se acuerda de actualizar. Está en
[website#5](https://github.com/Vasak-OS/website/issues/5) junto con el
notificador.
