# Calibre Kindle - ComicKFX

A Calibre plugin for generating Kindle-optimized KFX files from CBZ comics.

ComicKFX integrates comic-to-KFX conversion directly into Calibre, providing optimized layouts, double-page splitting,
configurable reading direction, and native Kindle reading features.

This project is based on [kckfxgen](https://github.com/Exhen/kckfxgen), with additional features and a dedicated Calibre
plugin interface.

## Why KFX?

KFX is one of the best formats for reading comics on Kindle devices because it integrates directly with the native
Kindle reader.

Unlike standard image-based formats, KFX supports Kindle-specific features that provide a better reading experience and
make full use of the device's screen.

Some of its key advantages include:

- **Full-screen reading:** Pages can use the entire screen without additional margins.
- **Double-page spreads:** Wide comic pages can be automatically split into two sequential views.
- **Landscape mode:** View complete double-page spreads in landscape orientation.
- **Native Kindle features:** Take advantage of the reading features and interface provided by the native Kindle reader.
- **Optimized reading experience:** Enjoy smooth navigation and seamless integration with the Kindle library.

## Requirements

- [Calibre](https://calibre-ebook.com/es/download)
- A Kindle device (jailbreaking is not required)
- A CBZ comic file (most importantly!)

## Installation

1. Download `generate_comic_kfx.zip`.
2. Open Calibre and navigate to **Preferences > Advanced > Plugins**.
3. Click **Load plugin from file**.
4. Select the downloaded `.zip` file.
5. Restart Calibre to complete the installation.

## Add to Toolbar

1. Go to **Preferences > Toolbars & menus**.
2. Select **The main toolbar** from the left-hand column.
3. Find **Generate Comic KFX** in the available actions.
4. Move it to the right-hand column and place it at your preferred position.

## How to Use

1. Select one or more comics in your Calibre library.
2. Click the **Generate Comic KFX** button.

![Toolbar icon](assets/toolbar_icon.png)

A configuration window will open, allowing you to select the reading direction:

- **LTR (Left to Right)**
- **RTL (Right to Left)**

![Configuration window](assets/gckfx_window.png)

## Experimental Features

- **Trim whitespace (keep page proportions):** BLA VLA VLA
- **Trim whitespace (fill target screen proportions)** BLA VLA VLA

## Experimental Features

> **Warning:** These features are experimental and may cause rendering glitches, clipped artwork, or unexpected framing
> on certain pages.

- **Trim whitespace (keep page proportions):** Removes outer margins around page content while keeping each page's
  original aspect ratio intact.
- **Trim whitespace (fill target screen proportions):** Removes outer margins and adapts the crop box to the target
  device's aspect ratio to maximize screen utilization, at the risk of tighter edge cropping.

## The Result

**Single-page layouts**

Regular pages are displayed full-screen, without any additional margins.

![Single page](assets/page_sample.png)

**Double-page layouts**

For double-page spreads, the Kindle automatically splits the image into two halves and displays them sequentially.

<table>
  <tr>
    <td><img src="assets/page_left.png" alt="Left page" /></td>
    <td><img src="assets/page_right.png" alt="Right page" /></td>
  </tr>
</table>

**Full-page landscape view**

Double-page spreads also include a popup that allows you to view the entire page in landscape orientation.

![Landscape view](assets/page_landscape.png)

## Additional KFK Features

The KFX format also provides access to additional Kindle features, enhancing the reading experience.

<table>
  <tr>
    <td><img src="assets/page_extra1.png" alt="Additional feature 1" /></td>
    <td><img src="assets/page_extra2.png" alt="Additional feature 2" /></td>
  </tr>
</table>

