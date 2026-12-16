# Calibre Kindle - ComicKFX

A Calibre plugin for creating Kindle-optimized KFX comics from CBZ archives, designed to deliver the native reading
experience of commercially published Kindle comics.

ComicKFX brings your personal comic collection to Kindle without compromising the reading experience. Its goal is
simple: make your own comics feel just like comics purchased from the Amazon Kindle Store.

By adapting comic pages to the screen characteristics of each Kindle device and taking advantage of the native Kindle
reader, ComicKFX delivers sharp images, smooth navigation, responsive zoom, and seamless integration with your Kindle
library.

This project is based on [kckfxgen](https://github.com/Exhen/kckfxgen), with additional features and a dedicated Calibre
plugin interface.

## Why KFX?

KFX provides access to the native Kindle reading environment, allowing personal comic collections to benefit from the
same reading interface and device capabilities used by commercially published Kindle comics.

ComicKFX focuses not just on generating valid KFX files, but on delivering an optimized reading experience across
different Kindle devices.

Key features include:

- **Device-specific optimization:** Comic pages are scaled according to the screen resolution, DPI, and aspect ratio of
  the target Kindle.
- **Sharp image rendering:** Preserve image quality while adapting pages to the device's display.
- **Smooth navigation:** Fast page turns and responsive navigation, including fast page advancement.
- **Responsive zoom:** Enjoy fluid zooming when inspecting comic artwork and details.
- **Double-page spreads:** Automatically split wide comic pages into two sequential views.
- **Landscape mode:** View complete double-page spreads in landscape orientation.
- **Native Kindle experience:** Read your comics using the original Kindle interface and its built-in reading features.
- **Seamless library integration:** Keep your converted comics alongside your other Kindle books.

## Requirements

- [Calibre](https://calibre-ebook.com/es/download)
- A Kindle device (jailbreaking is not required)
- A CBZ comic file (most importantly!)

## Installation

1. Download `generate_comic_kfx-vx.x.x.zip`.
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

## Additional KFX Features

The KFX format also provides access to additional Kindle features, enhancing the reading experience.

<table>
  <tr>
    <td><img src="assets/page_extra1.png" alt="Additional feature 1" /></td>
    <td><img src="assets/page_extra2.png" alt="Additional feature 2" /></td>
  </tr>
</table>

