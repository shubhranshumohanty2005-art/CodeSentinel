// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { Component } from 'react';
import { getSafeErrorMessage } from '../../utils/errorDisplay';
import { reportClientError } from '../../utils/sentry';

// React Error Boundaries require a class component implementing getDerivedStateFromError
// and/or componentDidCatch; there is no functional hook equivalent in React 18.
export default class ErrorBoundary extends Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, requestId: null };
    this.handleReload = this.handleReload.bind(this);
  }

  static getDerivedStateFromError(error) {
    const { requestId } = getSafeErrorMessage(error);
    return { hasError: true, requestId };
  }

  componentDidCatch(error, _errorInfo) {
    // Log only the sanitized requestId to avoid leaking stack traces or tokens.
    if (this.state.requestId) {
      console.error('Unhandled UI error', { requestId: this.state.requestId });
    } else {
      console.error('Unhandled UI error');
    }
    reportClientError(error, { requestId: this.state.requestId, component: 'ErrorBoundary' });
  }

  handleReload() {
    if (typeof window !== 'undefined') {
      window.location.reload();
    }
  }

  render() {
    if (!this.state.hasError) {
      return this.props.children;
    }

    const { requestId } = this.state;

    return (
      <div
        role="alert"
        className="min-h-screen w-full flex items-center justify-center px-4 py-12 bg-[#0B0E1A] text-slate-100"
      >
        <div className="w-full max-w-md rounded-2xl border border-red-500/30 bg-[#121629]/90 p-6 shadow-2xl space-y-4 text-center">
          <h1 className="text-lg font-semibold text-red-300">
            Something went wrong
          </h1>
          <p className="text-sm text-slate-300 leading-relaxed">
            An unexpected error occurred while rendering this page. Please reload to try again.
          </p>
          {requestId && (
            <p className="text-xs font-mono text-slate-400" data-testid="boundary-request-id">
              {`Request ID: ${requestId}`}
            </p>
          )}
          <div className="pt-1">
            <button
              type="button"
              onClick={this.handleReload}
              className="px-4 py-2 rounded-lg bg-cyan-500/20 hover:bg-cyan-500/30 border border-cyan-400/40 text-cyan-200 text-sm font-medium transition-colors"
            >
              Reload page
            </button>
          </div>
        </div>
      </div>
    );
  }
}
