export default function ProductPreviewCard() {
  return (
    <section className="session-preview" id="session-preview" aria-labelledby="preview-title">
      <div className="preview-heading">
        <div>
          <p className="preview-label">Workspace preview</p>
          <h2 id="preview-title">Live class</h2>
        </div>
        <span className="preview-example">Example</span>
      </div>
      <div className="preview-topic">
        <span>Current topic</span>
        <strong>Binary search trees</strong>
      </div>
      <div className="preview-question">
        <span>Suggested question</span>
        <p>What happens to the in-order traversal if we delete a node with two children?</p>
      </div>
      <p className="preview-foot">Based on Unit 4 notes · AI assistant</p>
    </section>
  );
}
