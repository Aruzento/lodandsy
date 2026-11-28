# ADR-025 — world grid и отдельный Map Editor

Утверждённая итерация5 заменяет grid pass и встроенный edit mode ADR021. Владелец
отклонил встроенный интерфейс4: он не является целевым или принятым. Viewer и editor —
два ADS окна map:UUID / map-editor:UUID, одна Map Entity/ModuleSession/Undo/writer/tiles.
Камеры/selection каждого view независимы, сохраняются отдельно. Map deletion/project close
закрывают оба; повтор open editor фокусирует существующий. Режим-checkbox и длинное меню
редактирования viewer удалены. Editor: tools/layers/palette слева, canvas, inline transform
properties выделенного объекта справа; select/pan/place, Escape отменяет текущий drag.

Смещение воспроизведено на настоящем viewport.render при ненулевом target origin и DPR:
старый deviceTransform уже включал paint-engine offset, resetTransform сохранял engine
translation — offset применялся повторно. Теперь QPainter рисует world lines под текущей
матрицей ровно один раз, clip map rect в тех же world coords, zero-width cosmetic pen
один физический пиксель, AA только grid выключен. Никаких ручных постоянных компенсаций.
12live raster cases ×3pan/resize: known background bounds + known world line, zoom .73/
1.37/4 и DPR1/1.25/1.5/2. Старый код падал, новый проходит (27.13s). Это не ручная mixedDPI
приёмка. LOD только viewport lines, source tiles/libvips/footprint сохраняются.

MapGrid.snap/snap_point и UI/codec/calls удалены, токены свободны. Map payload5/SQLite12.
Palette использует bounded existing media decoder и visible48px previews с LRU128, native
worker source backgrounds не декодируются сюда. Raster objects/layers остаются отдельными
от Card/Token; delete layer с данными требует подтверждения. Vector roads/walls/fog/lighting/
combat/BigMap не реализуются. Результат native window/UI lifecycle и benchmark — отчёт5.

Итерация6-rev3 заменяет соответствующие границы владельцев, refs/semantic input, graphite composition и crop lifecycle: ADR-027/028/029. Исторические имена смешанных controllers/sessions выше больше не используются.

## ARU-81 поверх v0.02

Рамка, угловые ручки, вращение и расчёт масштаба с фиксированной опорой общие для
редактора и игровой карты. Жест `PlacedAssetObject` в редакторе хранит исходную
геометрию и локальный предпросмотр. Исторические `x` и `y` по-прежнему обозначают
верхний левый угол в системе объекта. Поворот на холсте компенсирует смещение
этого угла, сохраняя мировой центр в пределах допустимых координат. Геометрия
за пределами формата отклоняется с сообщением. Escape, Space и изменение исходного объекта отменяют
предпросмотр. Боковая форма показывает предпросмотр и сохраняет только явно
изменённые числовые поля. Viewer и Player получают подтверждённую геометрию
через `MapsService` и тот же `MapEdit`.

Системный буфер передаёт типизированный снимок размещения с UUID проекта и карты.
Вставка проверяет проект, доступность вложения и видимость слоя. Дубликат получает
новый UUID, смещение и общий `asset_id`. Вставка внутри карты сохраняет исходный
слой, между картами использует выбранный слой назначения. Команды холста
действуют при фокусе в редакторе карты. Форматы SQLite и Map остаются в рамках v0.02.
