/* SPDX-License-Identifier: Apache-2.0
 *
 * An image that Mesa draws without a screen: its driver llvmpipe has LLVM compile the shaders.
 * Prints the driver, then a digest of the pixels and some of them. */
#include <GL/osmesa.h>
#define GL_GLEXT_PROTOTYPES
#include <GL/gl.h>
#include <GL/glext.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

enum
{
    SIZE = 256
};

static const char* vertex = "#version 130\n"
                            "in vec2 place; out vec2 at;\n"
                            "void main() { at = place; gl_Position = vec4(place, 0.0, 1.0); }\n";
static const char* fragment =
    "#version 130\n"
    "in vec2 at; out vec4 color; uniform sampler2D image;\n"
    "void main() {\n"
    "  vec2 z = vec2(0.0); int n = 0;\n"
    "  while (n < 64 && dot(z, z) < 4.0) {\n"
    "    z = vec2(z.x * z.x - z.y * z.y, 2.0 * z.x * z.y) + at * 1.5 - vec2(0.5, 0.0); n++;\n"
    "  }\n"
    "  color = mix(texture(image, at * 0.5 + 0.5), vec4(sin(float(n)), cos(float(n)), 0.3, 1.0),\n"
    "              float(n) / 64.0);\n"
    "}\n";

#define GET(type, name) type name = (type)OSMesaGetProcAddress(#name)

static GLuint compiled(GLenum kind, const char* text)
{
    GET(PFNGLCREATESHADERPROC, glCreateShader);
    GET(PFNGLSHADERSOURCEPROC, glShaderSource);
    GET(PFNGLCOMPILESHADERPROC, glCompileShader);
    GET(PFNGLGETSHADERIVPROC, glGetShaderiv);
    GLint done = 0;
    GLuint shader = glCreateShader(kind);
    glShaderSource(shader, 1, &text, NULL);
    glCompileShader(shader);
    glGetShaderiv(shader, GL_COMPILE_STATUS, &done);
    if (!done)
        exit(3);
    return shader;
}

int main(void)
{
    static uint8_t pixels[SIZE * SIZE * 4], image[64 * 64 * 4];
    static const float corners[] = {-1, -1, 3, -1, -1, 3};
    const int wanted[] = {OSMESA_FORMAT, OSMESA_RGBA, OSMESA_CONTEXT_MAJOR_VERSION, 3, 0};
    OSMesaContext context = OSMesaCreateContextAttribs(wanted, NULL);
    if (!context || !OSMesaMakeCurrent(context, pixels, GL_UNSIGNED_BYTE, SIZE, SIZE))
        return 2;
    printf("%s, %s\n", glGetString(GL_RENDERER), glGetString(GL_VERSION));
    GET(PFNGLCREATEPROGRAMPROC, glCreateProgram);
    GET(PFNGLATTACHSHADERPROC, glAttachShader);
    GET(PFNGLLINKPROGRAMPROC, glLinkProgram);
    GET(PFNGLUSEPROGRAMPROC, glUseProgram);
    GET(PFNGLVERTEXATTRIBPOINTERPROC, glVertexAttribPointer);
    GET(PFNGLENABLEVERTEXATTRIBARRAYPROC, glEnableVertexAttribArray);
    GLuint program = glCreateProgram();
    glAttachShader(program, compiled(GL_VERTEX_SHADER, vertex));
    glAttachShader(program, compiled(GL_FRAGMENT_SHADER, fragment));
    glLinkProgram(program);
    glUseProgram(program);
    for (unsigned i = 0; i < sizeof image; i++)
        image[i] = (uint8_t)(i * 2654435761u >> 24);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, 64, 64, 0, GL_RGBA, GL_UNSIGNED_BYTE, image);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
    glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, corners);
    glEnableVertexAttribArray(0);
    glDrawArrays(GL_TRIANGLES, 0, 3);
    glFinish();
    uint64_t digest = 14695981039346656037u;
    unsigned colors = 0;
    for (unsigned i = 0; i < sizeof pixels; i++)
    {
        digest = (digest ^ pixels[i]) * 1099511628211u;
        colors += i >= 4 && pixels[i] != pixels[i - 4];
    }
    printf("error %u, pixels %016llx, %u changes\n", glGetError(), (unsigned long long)digest,
           colors);
    return colors < 1000;
}
