import { memo } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import "./message-markdown.css";

// Model output can contain private material. HTML stays text, embedded media
// never makes a request, and links cannot navigate to local app routes.
const components: Components = {
  h1: ({ children }) => <h3>{children}</h3>,
  h2: ({ children }) => <h4>{children}</h4>,
  img: ({ alt }) => <span>{alt}</span>,
  a: ({ href, children }) => /^https?:\/\//i.test(href ?? "")
    ? <a href={href} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">{children}</a>
    : <span>{children}</span>,
  table: ({ children }) => (
    <div className="markdown-table" role="region" aria-label="Таблица" tabIndex={0}>
      <table>{children}</table>
    </div>
  ),
};

const plugins = [remarkGfm];

export const MessageMarkdown = memo(function MessageMarkdown({ text }: { text: string }) {
  return <div className="message-markdown">
    <Markdown remarkPlugins={plugins} components={components}>{text}</Markdown>
  </div>;
});
