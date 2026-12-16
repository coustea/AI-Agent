import Lightbox, { type SlideImage } from "yet-another-react-lightbox";
import DownloadPlugin from "yet-another-react-lightbox/plugins/download";
import Fullscreen from "yet-another-react-lightbox/plugins/fullscreen";
import Zoom from "yet-another-react-lightbox/plugins/zoom";
import "yet-another-react-lightbox/styles.css";

const LIGHTBOX_PLUGINS = [Zoom, Fullscreen, DownloadPlugin];
const LIGHTBOX_RENDER = { buttonPrev: () => null, buttonNext: () => null };

export interface DiagramLightboxProps {
  open: boolean;
  onClose: () => void;
  src: string;
  alt: string;
  download?: SlideImage["download"];
  imageClassName?: string;
}

/** 按需懒加载的图片与矢量图解全屏灯箱，避免首屏引入 Lightbox 脚本与样式。 */
export default function DiagramLightbox({
  open,
  onClose,
  src,
  alt,
  download,
  imageClassName,
}: DiagramLightboxProps) {
  return (
    <Lightbox
      open={open}
      close={onClose}
      slides={[{ src, alt, download }]}
      plugins={LIGHTBOX_PLUGINS}
      carousel={{
        finite: true,
        ...(imageClassName ? { imageProps: { className: imageClassName } } : {}),
      }}
      render={LIGHTBOX_RENDER}
      zoom={{ maxZoomPixelRatio: 5, scrollToZoom: true }}
    />
  );
}
