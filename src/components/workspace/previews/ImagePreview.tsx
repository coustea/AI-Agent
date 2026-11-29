import Lightbox from "yet-another-react-lightbox";
import Fullscreen from "yet-another-react-lightbox/plugins/fullscreen";
import Inline from "yet-another-react-lightbox/plugins/inline";
import Rotate from "yet-another-react-lightbox/plugins/rotate";
import Zoom from "yet-another-react-lightbox/plugins/zoom";
import "yet-another-react-lightbox/styles.css";

export interface ImagePreviewProps {
  src: string;
  alt: string;
}

const PLUGINS = [Inline, Zoom, Rotate, Fullscreen];
const RENDER_SINGLE_SLIDE = {
  buttonPrev: () => null,
  buttonNext: () => null,
};

export default function ImagePreview({ src, alt }: ImagePreviewProps) {
  return (
    <div className="h-full w-full overflow-hidden rounded-xl border border-border bg-sidebar">
      <Lightbox
        key={src}
        slides={[{ src, alt }]}
        plugins={PLUGINS}
        carousel={{ finite: true }}
        render={RENDER_SINGLE_SLIDE}
        zoom={{ maxZoomPixelRatio: 4, scrollToZoom: true }}
        rotate={{ buttons: "both" }}
        inline={{ style: { width: "100%", height: "100%" } }}
      />
    </div>
  );
}
