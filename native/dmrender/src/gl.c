#include <GLES2/gl2.h>
#include <string.h>
#include <math.h>
#include <stdio.h>
#include "dm.h"

static GLuint prog, vbo;
static GLint uOff;
static int ready;

static const char *VS =
    "attribute vec2 aPos;\n"
    "uniform vec2 uOff;\n"
    "void main(){ gl_Position = vec4(aPos + uOff, 0.0, 1.0); }\n";
static const char *FS =
    "precision mediump float;\n"
    "uniform vec4 uColor;\n"
    "void main(){ gl_FragColor = uColor; }\n";

static GLuint sh(GLenum t, const char *src) {
    GLuint s = glCreateShader(t);
    glShaderSource(s, 1, &src, NULL);
    glCompileShader(s);
    GLint ok = 0; glGetShaderiv(s, GL_COMPILE_STATUS, &ok);
    if (!ok) { char log[256]; glGetShaderInfoLog(s, sizeof log, NULL, log); LOGE("shader: %s", log); return 0; }
    return s;
}

void dm_gl_init(void) {
    if (ready) return;
    GLuint v = sh(GL_VERTEX_SHADER, VS), f = sh(GL_FRAGMENT_SHADER, FS);
    if (!v || !f) return;
    prog = glCreateProgram();
    glAttachShader(prog, v); glAttachShader(prog, f);
    glBindAttribLocation(prog, 0, "aPos");
    glLinkProgram(prog);
    GLint ok = 0; glGetProgramiv(prog, GL_LINK_STATUS, &ok);
    if (!ok) { LOGE("program link failed"); return; }
    uOff = glGetUniformLocation(prog, "uOff");
    static const float quad[] = {-1,-1, 1,-1, -1,1, 1,1};
    glGenBuffers(1, &vbo);
    glBindBuffer(GL_ARRAY_BUFFER, vbo);
    glBufferData(GL_ARRAY_BUFFER, sizeof quad, quad, GL_STATIC_DRAW);
    ready = 1;
    LOGI("gl init ok prog=%u", prog);
}

/* 画一条随时间左右移动的红色半透明条：证明「渲染层已注入」 */
void dm_gl_draw(int w, int h) {
    if (!ready) { dm_gl_init(); if (!ready) return; }
    float t = (float)((double)(dm_now_ms() % 8000) / 8000.0);
    float x = -0.9f + 1.8f * (t < 0.5f ? t * 2.0f : (1.0f - t) * 2.0f);
    glViewport(0, 0, w, h);
    glDisable(GL_DEPTH_TEST);
    glDisable(GL_CULL_FACE);
    glEnable(GL_BLEND);
    glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA);
    glUseProgram(prog);
    glBindBuffer(GL_ARRAY_BUFFER, vbo);
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, 0);
    /* 缩小成 0.16x0.12 的小方块放进左上区域 */
    glUniform4f(glGetUniformLocation(prog, "uColor"), 1.0f, 0.15f, 0.15f, 0.85f);
    glUniform2f(uOff, x * 0.8f, 0.78f);
    glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
    glDisableVertexAttribArray(0);
    glUseProgram(0);
}
