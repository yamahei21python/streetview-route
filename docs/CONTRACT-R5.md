# 追補 R5（attribution と Google 透かし。公式 docs で確定した）

出典を 2026-12-03 に読んで確認。M2 の UI 実装はここに従う。

- `https://developers.google.com/maps/documentation/streetview/policies` — Street View Static の Policies と **Google Maps attribution requirements** 全文
- `https://developers.google.com/maps/premium/apikey/overview` — Premium Plan は **新規契約不可**
- `https://developers.google.com/maps/documentation/streetview/usage-and-billing` — SKU 名
- `docs/CONTRACT-R4.md` — 単価と無料上限

## A. 確定した事实

**A1. 画像内に焼き込まれた `Google` ロゴと `© …Google` は消せない。**
公式（Policies → "Included Google Maps attribution"）:
> Don't remove included attribution regardless of where it is displayed. Don't alter, hide, or obscure the attribution and make sure it is clearly visible against the background.

つまり **削除・隠蔽・トリミングでの切り取り・オーバーレイで覆う** すべて不可。画像の**下端を CSS で切り捨てる**のも hide に該当する。

**A2. 追加の透かしは要らない。**
公式: "You don't need to add extra attribution if the Content is shown on a Google Map where the attribution is already visible." 画像側に Google が入れた attribution が visible で出ているので、**1 枚ごとに透かしやテキストを重ねる必要はない**（重ねる行為自体より、元のを隠す方が問題）。

**A3. 透かしを除去する手段は無い。**
- Maps Static API 時代の **Premium Plan は新規受付を終了**（公式: "no longer available for sign up or new customers"）。新しい契約では使えない
- 個別の例外は **Sales でのカスタムライセンス**のみ。個人用途では非現実的
- 公式明記: "Google technical support engineers can't provide legal advice or grant exceptions to the Terms of Service"
- 個人利用・私的閲覧でも **規約は同じ**。商用かどうかは無関係

**A4. Dynamic Street View（Maps JS の `StreetViewPanorama`）に替えても消えない。**
attribution は Google の UI が描画する（同じく消せない）。ただし **画像ファイルを持たないので caching 制限に触れない**。単価は Static の約 2 倍（`Dynamic Street View` は Pro、$14/1,000 = $0.014/表示。Static は $0.007/枚）。**両方を同時に使うと二重課金**。

**A5. 用語は新しい表記へ。**
新規実装は `Google Maps`（`Google` 単体は旧推奨。当面許容、将来移行の期日を示す予定）。テキスト attribution は: 大文字・小文字を変えない / 複数行に折り返さない / 他言語にローカライズしない / `translate="no"` を付ける / font 400・12–16sp・白か `#1F1F1F` か `#5E5E5E`・コントラスト 4.5:1。ロゴを使う場合は高さ 16–19dp、clear space 左右上 10dp・下 5dp、 busy な背景では輪郭付き版。

**A6. Maps JavaScript API の地図は attribution を自分で描画する。**
その UI（"Google Maps" 表示やロゴ）を **CSS で `display:none` にしない**。第三者データのクレジットが必要な商材もある（その場合は "Map data: Google, …" の形）。うちは Dynamic Maps / Static Street View なので `Google Maps` だけで足りる。

**A7. EEA の別条件（"No Use With any Map" など）は請求先が日本なので適用外。** 参照だけ。

## B. M2 の UI 実装指示（违反にならないための形）

| ID | 指示 | 理由 |
|---|---|---|
| B1 | 画像は**等倍 640×640 を基準にフル表示**。高さ固定 + `object-fit: cover` で下端を切らない | 下端の © を切る = hide |
| B2 | 縮小する場合は **© 文が判読できること**を画面で確認（`max-width` で 640 を下回るときだけ） | "clearly visible / legible" |
| B3 | seq・距離・撮影年（`captured_date`）などの自前テキストは **画像の外**（上の見出しか下のキャプション領域、別要素）。画像の上に半透明オーバーレイを掛けて同じ辺を覆わない | 同視覚コンテナ内だが隠さない |
| B4 | カードは border / background color / 影 / 余白で **Google 由来のコンテンツだと区別**する | 公式 "visually distinguish" 要求 |
| B5 | 1 枚ごとの追加透かし・「Google Maps」テロップは**付けない**（画像内に既にあり） | A2 |
| B6 | ページ フッターにテキスト attribution を 1 行（`translate="no"`、1 行、ローカライズしない）。`streetview_route/{domain,planning,infra}/estimate.py` の `attribution` 値は `Google Maps` のまま | A5。地図 UI 用の明示も兼ねる |
| B7 | Maps JS の地図が描画する attribution / ロゴを CSS で隠さない。Full-Screen を使わない設定にする | A6 |
| B8 | Blob に保存するのは **attribution 焼き込み込みの元画像のまま**。透かしを落とした副本を作らない | 内容の改変 = alter |
| B9 | `pano_id` の保存は caching 例外（公式明記）。plan に記録する `pano_id` はこの例外で正しい | policies "Exceptions from caching restrictions" |

## C. 表示方式の 2 択（判断はユーザー。1 つを選ぶ）

- **方式 1（現行）**: Static Street View で画像を取得し Blob に保存。透かしは焼き込みで消えない。表示時に追加は不要。**私的アーカイブが残る**（caching 規約は違反を自認して受け済み）
- **方式 2**: 表示は Maps JS の Dynamic Street View（画像を持たない・保存しない）。caching 規約に触れない。ただし**アーカイブは残らない**・単価が約 2 倍・透かし自体は同じく残る

**両方を同時に使わない**（同じ 1 枚に 2 課金）。

## D. これはやらない
- 透かしを CSS・画像加工で消す試み（不可）
- Sales へのカスタムライセンス相談（個人用途では過剰）
- Premium Plan の探索（新規契約不可）
