import { useEffect, useState } from "react";
import { AbsoluteFill, Audio, Composition, continueRender, delayRender, interpolate, staticFile, useCurrentFrame } from "remotion";

// 120 frames at 30 fps, 320x180: a moving bar, the frame number and a 4 s tone
const Fixture = ({ title }) => {
  const frame = useCurrentFrame();
  const x = interpolate(frame, [0, 119], [0, 280]);
  return (
    <AbsoluteFill style={{ backgroundColor: "#123", color: "white", fontSize: 28, fontFamily: "DejaVu Sans" }}>
      <div style={{ position: "absolute", left: x, top: 120, width: 40, height: 40, background: "#fc3" }} />
      <div style={{ padding: 12 }}>{title} {frame}</div>
      <Audio src={staticFile("tone.wav")} />
    </AbsoluteFill>
  );
};

// no background: a fade, a translucent box and a glow, over nothing
const Clear = () => {
  const frame = useCurrentFrame();
  const box = { position: "absolute", top: 40, width: 80, height: 80 };
  return (
    <AbsoluteFill>
      <div style={{ ...box, left: 20, background: "#c33", opacity: interpolate(frame, [0, 9], [0.1, 0.9]) }} />
      <div style={{ ...box, left: 120, background: "rgba(255,255,255,0.5)" }} />
      <div style={{ ...box, left: 220, boxShadow: "0 0 30px 10px rgba(255,200,0,0.5)" }} />
    </AbsoluteFill>
  );
};

// the colour a file of public/ names, grey where there is none: what a job's own files are tested with
const Given = () => {
  const [colour, setColour] = useState(null);
  const [handle] = useState(() => delayRender());
  useEffect(() => {
    fetch(staticFile("given/color.txt")).then((r) => (r.ok ? r.text() : "#808080"))
      .then((t) => { setColour(t.trim()); continueRender(handle); });
  }, [handle]);
  return <AbsoluteFill style={{ backgroundColor: colour }} />;
};

// every frame takes half a second: a part still running when the test does something to its node
const Slow = () => {
  const frame = useCurrentFrame();
  useEffect(() => {
    const handle = delayRender();
    setTimeout(() => continueRender(handle), 500);
  }, [frame]);
  return <AbsoluteFill style={{ backgroundColor: "#123" }} />;
};

export const Root = () => (
  <>
    <Composition id="Fixture" component={Fixture} durationInFrames={120} fps={30} width={320} height={180}
                 defaultProps={{ title: "VoxArbor" }} />
    {/* an odd size: the video is encoded one pixel smaller each way */}
    <Composition id="Odd" component={Fixture} durationInFrames={10} fps={30} width={321} height={181}
                 defaultProps={{ title: "odd" }} />
    <Composition id="Clear" component={Clear} durationInFrames={10} fps={30} width={320} height={180} />
    <Composition id="Given" component={Given} durationInFrames={5} fps={30} width={320} height={180} />
    <Composition id="Slow" component={Slow} durationInFrames={120} fps={30} width={320} height={180} />
  </>
);
